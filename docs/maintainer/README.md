# Maintainer notes

These notes describe one maintainer's own machine and planning tools. Nothing here is needed to
install, configure or use the router. Public docs link here instead of repeating these details,
and the docs hygiene check (`.github/workflows/docs-hygiene.yml`) does not scan this folder.

## Planning board

The maintainer's planning board for the Router Brain proposal
([ROUTER_BRAIN.md](../ROUTER_BRAIN.md)): https://github.com/users/ovhirup/projects/2

## Notch and iPhone approval apps

Moved from [ROUTER_BRAIN.md section (i)](../ROUTER_BRAIN.md#i-notch-actionable-approvals).
The code lives outside this repo, in the maintainer's own checkouts:

- `~/dev/notch-dashboard` (ovhirup/notch-dashboard): `RouterNotchCore/OrchestrationLogic.swift` banners,
  `ProjectsLogic.swift` counts, `RouterNotch/ActivityWorkspace.swift`, `RequestCenter.swift`.
- `~/dev/router-live` (DLR Live iPhone): `RouterLiveCore/RejectAction.swift`,
  `RouterLiveRelayKit/RequestInbox.swift`, `PushPolicy.swift`.

## Maintainer's machine

The worker order, class ranks and the 16 GB Apple Silicon M4 sizing used in examples across the docs
are the maintainer's choices. The maintainer acts as the human approver (repository admin) for
push, merge and PR approval on this repository.
