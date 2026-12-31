# Backlog

Ideas that aren't designed yet. Each one gets its own spec, plan and pull request when it is picked up.

## Dashboard to manage and interact with workers

A web page for seeing what the workers are doing and controlling them.

- **Asked for:** managing workers and interacting with them.
- **To settle in the design:**
  - What "interact" covers: for example pausing, retrying failed jobs, starting a scan, or chatting with documents.
  - Who may use it. Tokens identify ordinary users today; there is no administrator role.
  - How it shows failures without revealing the names of private files.
- **Builds on:** connection status and failed jobs from step 1, and the metrics planned for the operations step.
- **Changes the design:** a web UI is currently listed as a non-goal.
