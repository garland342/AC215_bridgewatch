# Cloud SQL cost control

Use the local Compose demo and disposable CI database for builds, tests and demos. Keep managed Cloud SQL stopped between explicitly requested cloud sessions.

For work requiring the shared bridgewatch-pg instance in bridgewatch-511901, coordinate exclusive use and execute the entire foreground workload with `./deploy/cloud-sql run COMMAND [ARGS...]`. Wait for any remote job using the database to finish inside that command. The wrapper requests shutdown on exit, including command failure, and checks for activation policy NEVER.

If cleanup fails, the host disappears, or you started Cloud SQL manually for the task, run `./deploy/cloud-sql stop` at the earliest opportunity and verify with `./deploy/cloud-sql status`. Report any unverified shutdown and show the user the stop command. A suspended instance with policy ALWAYS still needs attention when billing resumes.
