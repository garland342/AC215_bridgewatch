# Cloud SQL cost control

The shared bridgewatch-pg instance in bridgewatch-511901 serves production: the live site at https://bridgewatch.dev searches its documentation, and the hourly pipeline ingests into it. It therefore runs continuously (activation policy ALWAYS) and is billed while it runs. Don't stop it, and don't use `./deploy/cloud-sql run` against it: the wrapper expects policy NEVER and shuts the instance down on exit, which takes down production search and ingestion. Check its state with `./deploy/cloud-sql status`.

Use the local Compose demo and disposable CI database for builds, tests and demos, so they add no load or cost to the production database.

If production is ever taken down and the instance set to policy NEVER, these rules apply instead: coordinate exclusive use and execute the entire foreground workload with `./deploy/cloud-sql run COMMAND [ARGS...]`. Wait for any remote job using the database to finish inside that command. The wrapper requests shutdown on exit, including command failure, and checks for activation policy NEVER. If cleanup fails, the host disappears, or you started Cloud SQL manually for the task, run `./deploy/cloud-sql stop` at the earliest opportunity and verify with `./deploy/cloud-sql status`. Report any unverified shutdown and show the user the stop command.

A suspended billing account stops the instance whatever its policy; with policy ALWAYS it starts again when billing resumes, so check it then.
