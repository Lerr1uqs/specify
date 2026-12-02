## ADDED Requirements

### Requirement: Web review priority adjustment

`specify web` SHALL allow adjusting an active change's priority within P0–P4 from the review page. The page MUST provide two equivalent entry points: activating the change's priority badge, and opening the change entry's context menu. Both MUST list all five priorities and mark the current one. A successful adjustment SHALL write the change metadata under the same rules as `specify change priority`: archived changes MUST be rejected, an unchanged value MUST NOT rewrite the file or advance `updatedAt`, and every other accepted value SHALL advance `updatedAt`. Adjustments SHALL be last-write-wins; the page MUST NOT require a revision token, lock, or conflict prompt. Every other review interaction SHALL remain read-only, and an adjustment MUST NOT change a change's lifecycle state, directory, tasks, or deltas.

#### Scenario: Adjust from the priority badge

- **WHEN** a user activates the priority badge of an active change in the change list and selects P1
- **THEN** the change's `meta-data.yaml` stores P1 as its priority
- **AND** the reloaded page shows the P1 badge and orders the change within its status group by P0–P4

#### Scenario: Adjust from the context menu

- **WHEN** a user opens the context menu on an active change entry and selects P3
- **THEN** the change's priority becomes P3
- **AND** no drag gesture is required for either entry point

#### Scenario: Reject an archived change

- **WHEN** an adjustment targets an archived change
- **THEN** the server refuses the write and returns a readable reason
- **AND** the page shows that reason in a dialog while the change metadata stays unchanged

#### Scenario: Report an invalid adjustment

- **WHEN** a request names an unknown change or a value outside P0–P4
- **THEN** the server refuses the write and returns a readable error
- **AND** the page shows the error in a dialog without losing the current selection, expanded entries, or scroll position

#### Scenario: Keep the adjusted change visible

- **WHEN** the new priority no longer satisfies the active priority filter
- **THEN** the page opens the adjusted change with the priority filter removed so the result remains visible

#### Scenario: Keep the review read-only elsewhere

- **WHEN** the page serves any read request for the review page, the revision probe, or a static asset
- **THEN** no file in the project changes

#### Scenario: Leave lifecycle data untouched

- **WHEN** an adjustment succeeds
- **THEN** the change's status directory, `change.md`, `tasks.md`, deltas, and sync receipt stay unchanged
