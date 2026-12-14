"""BridgeWatch's Google Cloud resources, declared with Pulumi.

This program does not create anything itself. Each resource below *registers*
what should exist; the Pulumi engine compares that list with its state (what
it created before) and asks the Google Cloud provider to create, update or
delete the difference. Running `pulumi up` twice in a row therefore changes
nothing the second time.

It declares:

1. The Kubernetes Engine API, switched on (it is off in a new project).
2. An identity for the cluster's machines, with only the roles they need.
3. The registry for our container images (adopted), which the machines may pull from.
4. The GKE Autopilot cluster itself.
5. An identity for the backend API's pods (Workload Identity): Vertex AI and
   Cloud SQL access, for those pods only.
6. A billing budget that emails an alert as spending grows.
7. The state bucket: BridgeWatch's shared files (subscriptions, outbox,
   reports, monitor state), mounted into pods as a folder, plus the
   identities of the two workloads that write it.
8. The hourly pipeline's other permissions: Vertex AI, Cloud SQL and the
   docs bucket.
9. The public entrance: a static IP for the Ingress (HTTPS load balancer),
   and read-only access to the state bucket for the backend API.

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

# Our own settings live under the project's namespace ("bridgewatch-infra:"),
# set with e.g. `pulumi config set billingAccount 0123AB-...`.
config = pulumi.Config()
BILLING_ACCOUNT = config.require("billingAccount")

# Where the cluster's workloads live (k8s/namespace.yaml). Workload Identity
# names a pod's identity as "<namespace>/<Kubernetes service account>".
K8S_NAMESPACE = "bridgewatch"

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
# Kubernetes runs containers from images it pulls from a registry. Ours is the
# project's Artifact Registry repository "bridgewatch", in the cluster's region
# (pulls stay in-region: faster, and no cross-region network charges). Images
# are addressed as <region>-docker.pkg.dev/<project>/bridgewatch/<name>:<tag>.
#
# It was created by hand for Milestone 3, and Pulumi *adopted* it with a
# one-time import (`pulumi.ResourceOptions(import_=<its Google ID>)`): Pulumi
# recorded the existing repository in its state instead of creating one,
# which only works when the settings below describe it exactly as it is
# (format DOCKER, no description). Its M3 images still serve the M3 Cloud Run
# service and are cited in docs/evidence/milestone3; our GKE images live next
# to them.
#
# protect=True: Pulumi refuses to delete this resource, even if it is removed
# from this file or the stack is destroyed, so the M3 images can't be lost by
# accident. Deleting it would take a deliberate `pulumi state unprotect` first.
registry = gcp.artifactregistry.Repository(
    "bridgewatch-registry",
    repository_id="bridgewatch",
    location=REGION,
    format="DOCKER",
    opts=pulumi.ResourceOptions(protect=True),
)

# The nodes may pull (read) images from this repository only: not push, and
# not read any other repository in the project.
#
# RepositoryIamMember is *additive*: it adds this one member to the role and
# leaves the repository's other members alone (the M3 pipeline's service
# account and Vertex AI's service agent also read from it). The authoritative
# alternatives, RepositoryIamBinding (owns every member of one role) and
# RepositoryIamPolicy (owns the whole policy), would remove those.
gcp.artifactregistry.RepositoryIamMember(
    "gke-nodes-pull-bridgewatch",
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
# 5. The backend API's identity (Workload Identity)
# ---------------------------------------------------------------------------
# The backend API (Compose's "rag", the Kubernetes Service "api") calls Vertex
# AI to embed search queries and connects to Cloud SQL through the Cloud SQL
# Auth Proxy. Those permissions belong to *its pods only*, not to the nodes
# (section 2), or every pod on a node would inherit them.
#
# Workload Identity links two identities:
#   Kubernetes ServiceAccount "api" in namespace "bridgewatch"   (k8s/api.yaml)
#     --may act as-->  Google service account bridgewatch-k8s-api   (here)
# When code in the pod asks for Google credentials (ADC), GKE's metadata
# server hands it short-lived tokens for the Google account. No key files.
#
# A separate account from the Milestone 3 "bridgewatch-api" (made by hand for
# Cloud Run), so this deployment changes nothing the M3 service relies on.
api_account = gcp.serviceaccount.Account(
    "api",
    account_id="bridgewatch-k8s-api",
    display_name="BridgeWatch backend API pods (GKE)",
)
api_member = api_account.email.apply(lambda email: f"serviceAccount:{email}")

# Project-wide roles, each the narrowest that does the job:
#   aiplatform.user  -> call Vertex AI models (embeddings for /search)
#   cloudsql.client  -> open connections through the Cloud SQL Auth Proxy
#                       (it can't read or change the instance's settings)
for name, role in [("vertex", "roles/aiplatform.user"), ("cloudsql", "roles/cloudsql.client")]:
    gcp.projects.IAMMember(f"api-{name}-role", project=PROJECT, role=role, member=api_member)

# The trust link. The member names a Kubernetes identity, written in GKE's
# format: serviceAccount:<project>.svc.id.goog[<namespace>/<k8s account>].
# The role is granted *on the Google account* (not the project): "this one
# Kubernetes account may act as this one Google account", nothing broader.
# depends_on: the "<project>.svc.id.goog" identity pool is created together
# with the cluster, so Google rejects this binding before the cluster exists.
gcp.serviceaccount.IAMMember(
    "api-workload-identity",
    service_account_id=api_account.name,
    role="roles/iam.workloadIdentityUser",
    member=f"serviceAccount:{PROJECT}.svc.id.goog[{K8S_NAMESPACE}/api]",
    opts=pulumi.ResourceOptions(depends_on=[cluster]),
)

# ---------------------------------------------------------------------------
# 6. A billing budget alert
# ---------------------------------------------------------------------------
# The dashboard is public and Cloud SQL runs around the clock during the demo
# window, so a safety net: Google emails the billing account's admins when
# this project's spending in the current month crosses 50%, 90% and 100% of
# $50. A budget only *warns*; it never stops or caps anything.
budgets_api = gcp.projects.Service(
    "billing-budgets-api",
    service="billingbudgets.googleapis.com",
    disable_on_destroy=False,
)

# Budgets filter by project *number* (e.g. projects/123456789012), not ID.
project_number = gcp.organizations.get_project(project_id=PROJECT).number

gcp.billing.Budget(
    "monthly-budget",
    billing_account=BILLING_ACCOUNT,
    display_name="BridgeWatch monthly budget",
    budget_filter={"projects": [f"projects/{project_number}"]},
    amount={"specified_amount": {"currency_code": "USD", "units": "50"}},
    threshold_rules=[
        {"threshold_percent": 0.5},
        {"threshold_percent": 0.9},
        {"threshold_percent": 1.0},
    ],
    opts=pulumi.ResourceOptions(depends_on=[budgets_api]),
)

# ---------------------------------------------------------------------------
# 7. Shared state: a bucket mounted as a folder, and who may write it
# ---------------------------------------------------------------------------
# On the laptop every program shares one folder, monitor/data/. In the
# cluster the programs are separate pods, possibly on separate machines, and
# a container's own files vanish with the pod. This bucket replaces that
# folder: GKE's Cloud Storage FUSE driver mounts it into a pod at e.g. /data,
# so the code keeps reading and writing ordinary files.
#
# A bucket is not a real disk: file locks only work inside one pod. So the
# rule is ONE WRITER POD PER FILE:
#   webhook          -> subscribers.json (and runs app-sync itself)
#   hourly pipeline  -> monitor state, manifests, outbox, reports.jsonl
# Readers always see a whole old or a whole new file, because Cloud Storage
# replaces objects atomically.
#
# The long-term design is database tables (subscriptions, deliveries,
# reports) owned by one service; this is the simple version for the demo.
state_bucket = gcp.storage.Bucket(
    "state",
    name=f"{PROJECT}-state",
    location=REGION,
    # Permissions only through IAM, never per-object ACLs, and never public.
    uniform_bucket_level_access=True,
    public_access_prevention="enforced",
    # Every overwrite keeps the previous version as a "noncurrent" object,
    # so a bad write to subscribers.json can be undone.
    versioning={"enabled": True},
    # ...but don't keep old versions forever: delete them after 30 days.
    lifecycle_rules=[{
        "action": {"type": "Delete"},
        "condition": {"days_since_noncurrent_time": 30, "with_state": "ARCHIVED"},
    }],
)

# One Google service account per workload, like the backend's (section 5):
# each pod gets exactly its own permissions. Each is linked to a Kubernetes
# ServiceAccount of the same short name in namespace "bridgewatch".
# Further roles (Cloud SQL, Vertex AI, the docs bucket for the pipeline)
# are added in later steps, next to the workloads that need them.
workload_accounts = {}
for short_name, description in [
    ("webhook", "GitHub App webhook receiver (GKE)"),
    ("pipeline", "Hourly monitor + worker job (GKE)"),
]:
    account = gcp.serviceaccount.Account(
        short_name,
        account_id=f"bridgewatch-k8s-{short_name}",
        display_name=f"BridgeWatch {description}",
    )
    gcp.serviceaccount.IAMMember(
        f"{short_name}-workload-identity",
        service_account_id=account.name,
        role="roles/iam.workloadIdentityUser",
        member=f"serviceAccount:{PROJECT}.svc.id.goog[{K8S_NAMESPACE}/{short_name}]",
        opts=pulumi.ResourceOptions(depends_on=[cluster]),
    )
    # Granted on THIS bucket only (not the project): read, create, overwrite
    # and delete objects in it, nothing else. objectUser rather than
    # objectAdmin: it can't change the bucket's settings or permissions.
    gcp.storage.BucketIAMMember(
        f"{short_name}-state-bucket",
        bucket=state_bucket.name,
        role="roles/storage.objectUser",
        member=account.email.apply(lambda email: f"serviceAccount:{email}"),
    )
    workload_accounts[short_name] = account

# ---------------------------------------------------------------------------
# 8. The hourly pipeline's other permissions
# ---------------------------------------------------------------------------
# The pipeline job (k8s/pipeline.yaml) runs check -> manifest -> notify ->
# ingest -> analyze in one pod, as bridgewatch-k8s-pipeline. Beyond the
# state bucket (section 7) it needs:
#   aiplatform.user  -> ingest embeds document chunks; the agent calls Gemini
#   cloudsql.client  -> ingest writes chunks through the Cloud SQL Auth Proxy
#   docs bucket      -> ingest stores raw document snapshots there
pipeline_member = workload_accounts["pipeline"].email.apply(lambda email: f"serviceAccount:{email}")
for name, role in [("vertex", "roles/aiplatform.user"), ("cloudsql", "roles/cloudsql.client")]:
    gcp.projects.IAMMember(f"pipeline-{name}-role", project=PROJECT, role=role, member=pipeline_member)

# The docs bucket was made by hand before Pulumi (Milestone 2/3) and isn't
# managed here; a permission on it can still be granted by name. Pulumi then
# owns only this one binding, not the bucket.
gcp.storage.BucketIAMMember(
    "pipeline-docs-bucket",
    bucket=f"{PROJECT}-bridgewatch-docs",
    role="roles/storage.objectUser",
    member=pipeline_member,
)

# ---------------------------------------------------------------------------
# 9. The public entrance, and the API's read-only view of the state
# ---------------------------------------------------------------------------
# A reserved, unchanging public IP for the Ingress (k8s/ingress.yaml), which
# GKE turns into a Google Cloud HTTPS load balancer. The domain's DNS "A"
# record points here, and Google only issues the HTTPS certificate once it
# does, so the address must never change. GLOBAL because the Ingress creates
# a global (anycast) load balancer; a regional address wouldn't fit it.
# Reserved addresses cost a little while unused (~$0.01/hour) and nothing
# extra while attached to the load balancer.
entrance_ip = gcp.compute.GlobalAddress(
    "entrance-ip",
    name="bridgewatch-entrance",
    description="Public IP of the BridgeWatch Ingress (dashboard + GitHub webhook)",
)

# /subscriptions stays in the backend API, which reads subscribers.json and
# outbox/reports.jsonl from the state bucket (mounted read-only). objectViewer
# = read and list objects, never write: the webhook and the pipeline remain
# the only writers (section 7).
gcp.storage.BucketIAMMember(
    "api-state-bucket-read",
    bucket=state_bucket.name,
    role="roles/storage.objectViewer",
    member=api_member,
)

# ---------------------------------------------------------------------------
# 10. Continuous deployment: GitHub Actions may deploy, without a stored key
# ---------------------------------------------------------------------------
# .github/workflows/deploy.yml builds the images and applies k8s/ after CI
# passes on main. To do that it must act in this project. The old way is a
# service account key (a JSON file) saved as a GitHub secret: a password that
# never expires, and anyone who copies it is us. Workload Identity Federation
# replaces it with trust:
#
#   1. GitHub gives every workflow run a short-lived signed token (OIDC) that
#      says which repository, branch and workflow file it is.
#   2. Google checks the signature against GitHub's public keys (the pool's
#      provider below) and the claims against attribute_condition.
#   3. If both pass, Google hands the run a one-hour token for the deployer
#      account. Nothing long-lived exists to leak.
#
# The condition admits one workflow file on one branch of one repository:
# deploy.yml on main of the team repository (GitHub's spelling; the comparison
# is case-sensitive). A workflow on another branch, a fork, or another file
# in the same repository gets nothing.
GITHUB_REPOSITORY = config.get("githubRepository") or "garland342/AC215_bridgewatch"
DEPLOY_WORKFLOW = f"{GITHUB_REPOSITORY}/.github/workflows/deploy.yml@refs/heads/main"

# Federation needs two more Google APIs: STS swaps GitHub's token for a
# Google one; IAM Credentials issues the service account's access token.
federation_apis = [
    gcp.projects.Service(
        f"api-{name.split('.')[0]}", project=PROJECT, service=name, disable_on_destroy=False,
    )
    for name in ("sts.googleapis.com", "iamcredentials.googleapis.com")
]

github_pool = gcp.iam.WorkloadIdentityPool(
    "github-actions-pool",
    project=PROJECT,
    workload_identity_pool_id="github-actions",
    display_name="GitHub Actions",
    description="Workflow runs of the team repository (see infra/__main__.py, section 10)",
    opts=pulumi.ResourceOptions(depends_on=federation_apis),
)

github_provider = gcp.iam.WorkloadIdentityPoolProvider(
    "github-actions-provider",
    project=PROJECT,
    workload_identity_pool_id=github_pool.workload_identity_pool_id,
    workload_identity_pool_provider_id="github",
    display_name="GitHub",
    # Which claims of GitHub's token become attributes Google can check.
    attribute_mapping={
        "google.subject": "assertion.sub",
        "attribute.repository": "assertion.repository",
        "attribute.ref": "assertion.ref",
        "attribute.workflow_ref": "assertion.workflow_ref",
    },
    attribute_condition=f"assertion.workflow_ref == '{DEPLOY_WORKFLOW}'",
    oidc=gcp.iam.WorkloadIdentityPoolProviderOidcArgs(issuer_uri="https://token.actions.githubusercontent.com"),
)

deployer_account = gcp.serviceaccount.Account(
    "deployer",
    account_id="bridgewatch-deployer",
    display_name="BridgeWatch deployer (GitHub Actions: deploy.yml)",
    project=PROJECT,
)
deployer_member = deployer_account.email.apply(lambda email: f"serviceAccount:{email}")

# What a deploy needs, and nothing else: push images to our repository...
gcp.artifactregistry.RepositoryIamMember(
    "deployer-pushes-images",
    project=PROJECT,
    location=registry.location,
    repository=registry.name,
    role="roles/artifactregistry.writer",
    member=deployer_member,
)
# ...and create/update Kubernetes objects in the project's clusters (it can't
# change the cluster itself, its nodes, or anyone's IAM roles).
gcp.projects.IAMMember(
    "deployer-applies-manifests",
    project=PROJECT,
    role="roles/container.developer",
    member=deployer_member,
)

# The link: identities from the pool for the team repository may act as the
# deployer account. The provider's condition above has already narrowed them
# to deploy.yml on main; this names the repository again, in Google's
# documented attribute.repository/OWNER/REPO form, so a later, looser
# provider in this pool still could not reach this account from elsewhere.
gcp.serviceaccount.IAMMember(
    "github-deploys-as-deployer",
    service_account_id=deployer_account.name,
    role="roles/iam.workloadIdentityUser",
    member=pulumi.Output.concat(
        "principalSet://iam.googleapis.com/", github_pool.name, "/attribute.repository/", GITHUB_REPOSITORY,
    ),
)

# ---------------------------------------------------------------------------
# Outputs: printed after `pulumi up`, readable any time with `pulumi stack output`
# ---------------------------------------------------------------------------
pulumi.export("cluster_name", cluster.name)
pulumi.export("cluster_location", cluster.location)
pulumi.export("node_service_account", node_account.email)
# k8s/api.yaml's ServiceAccount annotation must name exactly this account.
pulumi.export("api_service_account", api_account.email)
pulumi.export("state_bucket", state_bucket.name)
# Point the domain's DNS "A" record at this address.
pulumi.export("entrance_ip", entrance_ip.address)
# .github/workflows/deploy.yml names these two (they are identifiers, not secrets).
pulumi.export("deploy_workload_identity_provider", github_provider.name)
pulumi.export("deploy_service_account", deployer_account.email)
for short_name, account in workload_accounts.items():
    pulumi.export(f"{short_name}_service_account", account.email)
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
