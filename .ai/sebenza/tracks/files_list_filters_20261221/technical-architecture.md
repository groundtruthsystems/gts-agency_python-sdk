# Technical Architecture — files list filters

Back to [design.md](./design.md).

Out of scope: no runtime, deployment, dependency or NFR change. The call keeps the existing `BaseDelegateClient`
transport (30 s timeout, GET auto-retry) and adds no dependency (handover §5). The only technical constraint, the
release gate (comand deployed with C1, release canary passed), is a release-process step recorded in
`design.md` `## Impact Analysis`, not architecture.
