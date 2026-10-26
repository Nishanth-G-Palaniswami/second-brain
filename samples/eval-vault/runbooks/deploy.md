# Deploy the dashboard

```bash
make deploy STAGE=prod
```
The deploy target refuses to run if `git status` is dirty, so commit or stash first. Roll back with `make rollback`, which redeploys the previous image tag.
