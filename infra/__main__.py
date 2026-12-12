"""BridgeWatch's Google Cloud resources, declared with Pulumi.

This program does not create anything itself. Each resource below *registers*
what should exist; the Pulumi engine compares that list with its state (what
it created before) and asks the Google Cloud provider to create, update or
delete the difference. Running `pulumi up` twice in a row therefore changes
nothing the second time.

Step 1 of the Kubernetes move declares four things:

1. The Kubernetes Engine API, switched on (it is off in a new project).
2. An identity for the cluster's machines, with only the roles they need.
3. A registry for our container images, which the machines may pull from.
4. The GKE Autopilot cluster itself.

What runs *inside* the cluster (Deployments, Services, CronJobs) is not here:
it is plain Kubernetes YAML in ../k8s, applied with kubectl.

Settings come from the stack's config (Pulumi.prod.yaml): `gcp:project` and
`gcp:region`, which the Google provider also reads on its own, so every
resource below lands in that project and region unless it says otherwise.
"""

import pulumi
import pulumi_gcp as gcp

gcp_config = pulumi.Config("gcp")
PROJECT = gcp_config.require("project")
REGION = gcp_config.require("region")

# ---------------------------------------------------------------------------
# 1. The Kubernetes Engine API
# ---------------------------------------------------------------------------
# Every Google service is an API that must be enabled per project before its
# resources can be created. Enabling one is free.
#
# disable_on_destroy=False: if this stack is ever destroyed, leave the API on.
# Turning an API off can break anything else in the project that uses it.
container_api = gcp.projects.Service(
    "container-api",
    service="container.googleapis.com",
    disable_on_destroy=False,
)

# ---------------------------------------------------------------------------
# 2. The cluster machines' identity (a Google service account)
# ---------------------------------------------------------------------------
# Every node (the VMs Autopilot starts to run our pods) acts as some service
# account when it pulls images or ships logs and metrics. Left unset, GKE uses
# the project's default compute service account, which usually holds the
# broad Editor role. A dedicated account with two narrow roles follows the
# principle of least privilege: a compromised node can do only what these
# roles allow.
#
# This is the *machines'* identity. Our programs (pods) get their own, narrower
# identities later through Workload Identity.
node_account = gcp.serviceaccount.Account(
    "gke-nodes",
    account_id="bridgewatch-gke-nodes",
    display_name="BridgeWatch GKE nodes",
    description="Identity of the GKE cluster's nodes: run as a node, pull our images. Managed by Pulumi (infra/).",
)

# `node_account.email` is an Output: a promise of a value that exists only
# after Google has created the account. `.apply` transforms it when it is
# known. Passing it into another resource is also how Pulumi learns the order
# (account first, then the role binding).
node_member = node_account.email.apply(lambda email: f"serviceAccount:{email}")

# The minimum a GKE node needs: register with the cluster, write logs and
# metrics. Google publishes this bundle as a single predefined role.
gcp.projects.IAMMember(
    "gke-nodes-node-role",
    project=PROJECT,
    role="roles/container.defaultNodeServiceAccount",
    member=node_member,
)

# ---------------------------------------------------------------------------
# 3. The image registry
# ---------------------------------------------------------------------------
# Kubernetes runs containers from images it pulls from a registry. Ours is an
# Artifact Registry repository in the cluster's region (pulls stay in-region:
# faster, and no cross-region network charges). Images are addressed as
# <region>-docker.pkg.dev/<project>/images/<name>:<tag>.
#
# A new repository on purpose: the older hand-made "bridgewatch" repository
# (Milestone 3 images) stays untouched.
registry = gcp.artifactregistry.Repository(
    "images",
    repository_id="images",
    location=REGION,
    format="DOCKER",
    description="Container images deployed to the BridgeWatch GKE cluster. Managed by Pulumi (infra/).",
)

# The nodes may pull (read) images from this repository only; not push, and
# not read any other repository in the project.
gcp.artifactregistry.RepositoryIamMember(
    "gke-nodes-pull-images",
    project=PROJECT,
    location=registry.location,
    repository=registry.name,
    role="roles/artifactregistry.reader",
    member=node_member,
)

# ---------------------------------------------------------------------------
# 4. The GKE Autopilot cluster
# ---------------------------------------------------------------------------
# The cluster's *control plane* (the API server kubectl talks to, and the
# controllers that keep reality matching our YAML) is run by Google. With
# Autopilot, Google also runs the *nodes*: it adds machines when pods need
# room and removes them when they don't, and we pay per pod's requested CPU
# and memory. An empty cluster costs only the management fee, which the GKE
# free tier covers for one Autopilot cluster per billing account.
cluster = gcp.container.Cluster(
    "bridgewatch",
    name="bridgewatch",
    # A region (not a zone) makes the cluster *regional*: its control plane
    # is replicated across the region's zones and survives losing one zone.
    # Autopilot clusters are always regional. us-east1 is where Cloud SQL is.
    location=REGION,
    enable_autopilot=True,
    # Nodes Autopilot creates run as our narrow service account (section 2).
    # The cloud-platform scope defers all permission checks to IAM roles.
    cluster_autoscaling={
        "auto_provisioning_defaults": {
            "service_account": node_account.email,
            "oauth_scopes": ["https://www.googleapis.com/auth/cloud-platform"],
        },
    },
    # Google upgrades Kubernetes automatically, to versions already proven on
    # the faster RAPID channel.
    release_channel={"channel": "REGULAR"},
    # `pulumi destroy`, or a change that would force a replacement, fails
    # instead of deleting the cluster. To really delete it, set this to False
    # and `pulumi up` first: deleting is always a deliberate, two-step act.
    deletion_protection=True,
    opts=pulumi.ResourceOptions(
        # Nothing the cluster *uses* comes from the API resource, so Pulumi
        # can't infer this order on its own: switch the API on first.
        depends_on=[container_api],
    ),
)

# ---------------------------------------------------------------------------
# Outputs: printed after `pulumi up`, readable any time with `pulumi stack output`
# ---------------------------------------------------------------------------
pulumi.export("cluster_name", cluster.name)
pulumi.export("cluster_location", cluster.location)
pulumi.export("node_service_account", node_account.email)
pulumi.export(
    "registry",
    pulumi.Output.concat(registry.location, "-docker.pkg.dev/", PROJECT, "/", registry.repository_id),
)
# The command that adds this cluster to your kubeconfig, so kubectl can reach it.
pulumi.export(
    "get_credentials",
    pulumi.Output.concat(
        "gcloud container clusters get-credentials ", cluster.name,
        " --location ", cluster.location, " --project ", PROJECT,
    ),
)
