# Scaling the production deployment

Manual scaling of the live GKE deployment (cluster `bridgewatch`, project
`bridgewatch-511901`, namespace `bridgewatch`), run on 2026-12-15 at
20:25 UTC with [deploy/scaling-demo.sh](../../deploy/scaling-demo.sh).

- **Full log:** [scaling-20261215T202522Z.log](scaling-20261215T202522Z.log),
  with every command, its output and a UTC timestamp.
- **Screenshots:** [scale-up.png](scale-up.png) and
  [scale-down.png](scale-down.png).

## What was scaled, and why

The **dashboard** Deployment ([k8s/dashboard.yaml](../../k8s/dashboard.yaml)):
nginx serving the built React app and forwarding `/api/` to the backend API.

- **Why it's safe to scale.** It is stateless, so any copy can answer any
  request and copies can be added or removed freely.
- **Its normal size.** It runs 2 replicas, with a PodDisruptionBudget that
  keeps at least one available.
- **Why not the others:**
  - the webhook writes the shared subscription file and is designed to run as
    a single copy;
  - the pipeline is a CronJob, not a Deployment.

## Commands

| Step | Command | Result |
| --- | --- | --- |
| Starting state | `kubectl -n bridgewatch get deployment dashboard` | `2/2` ready |
| Scale up | `kubectl -n bridgewatch scale deployment dashboard --replicas=5` | 3 new pods created |
| Wait for it | `kubectl -n bridgewatch rollout status deployment dashboard` | all 5 available after 13 s |
| Apply load | `seq 600 \| xargs -P 30 curl -s -o /dev/null -w '%{http_code}\n' https://bridgewatch.dev/` | `600 200`: every request succeeded, in 3 s |
| Scale down | `kubectl -n bridgewatch scale deployment dashboard --replicas=2` | 3 pods terminated |
| Check | `kubectl -n bridgewatch get deployment dashboard`, `curl https://bridgewatch.dev/` | `2/2` ready, site returns `200` |
| Kubernetes' record | `kubectl -n bridgewatch get events --sort-by=.lastTimestamp` | `Scaled up ... from 2 to 5`, `Scaled down ... from 5 to 2` |

To watch the pods change (the screenshots), run in a second terminal:

```bash
kubectl -n bridgewatch get pods -l app.kubernetes.io/name=dashboard -o wide -w
```

## What happened

**Scaling up (20:25:24 → 20:25:38 UTC):**

1. **The command.** `kubectl scale` changed the Deployment's desired replica
   count from 2 to 5.
2. **New pods.** The Deployment's ReplicaSet saw 2 pods where 5 were wanted
   and created three: `5vc9s`, `75h49` and `df2cp`.
3. **Fast start.** The scheduler placed them on an existing node, which had
   room, so Autopilot didn't need to add a machine. The image was already on
   that node, so each container started within about 2 seconds.
4. **Readiness checks.** Each pod's readiness probe failed once
   (`connection refused`: nginx was still starting), then passed. A pod
   receives traffic only after its probe passes, so no request reached a
   pod that wasn't ready.
5. **Load balancer.** Google's load balancer added each new pod as a
   backend (`Attach ... network endpoint`, then `LoadBalancerNegReady`)
   between 9 and 15 seconds after it was created.

![Scaling up: three new dashboard pods start next to the two existing ones, go from not ready (0/1) to ready (1/1), and pass the load balancer's readiness gate.](scale-up.png)

**Load (20:25:39 UTC):** 600 requests to https://bridgewatch.dev/, 30 at a
time, all returned HTTP 200 while five replicas shared them.

**Scaling down (20:25:43 → 20:25:47 UTC):**

1. The desired count went back to 2.
2. The ReplicaSet deleted the three newest pods (`Killing ... Stopping
   container nginx`) and kept the two that had been running for nearly 3
   hours.
3. The terminating pods were removed from the load balancer, and the site
   kept answering `200` throughout.

![Scaling down: the three added pods move to Terminating while the two original pods keep serving.](scale-down.png)

## Notes

- **Scale back to 2 at the end.** The manifest declares 2 replicas, and the
  next CD deploy (`kubectl apply`) would reset the count to 2 anyway. The
  script always ends at 2, even if a step fails.
- **`kubectl top` listed only the two original pods.** Metrics for new pods
  appear about a minute after they start, and the load lasted 3 seconds.
- **This was manual scaling.** No HorizontalPodAutoscaler is configured for
  the dashboard. Separately, Autopilot scales the nodes themselves to fit
  whatever pods are requested.
- **The CI scaling gate is a separate test.** CI's Kubernetes job runs a
  separate scaling test (`deploy/k8s/scale.sh`) on a throwaway kind cluster;
  see [docs/kubernetes.md](../kubernetes.md). This page is the production
  cluster.
