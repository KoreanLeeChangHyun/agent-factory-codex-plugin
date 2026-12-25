---
name: structure
description: Split a codebase's directories by domain so parallel Work can own disjoint paths. Use when laying out a project, placing new code, splitting large files or planning a directory refactor.
metadata:
  specification-id: structure
---

# Agent Factory Structure

<a id="purpose"></a>

## 1. Purpose

- Divide directories by domain as far as the code allows, so that one change touches one
  domain directory and several Work can edit different domains at the same time without
  touching the same file.
- Apply when creating a project layout, adding a module or feature, splitting a large file
  or planning a directory refactor. A project's own architecture Documents take precedence
  where they decide a layout; apply this guide to everything they leave open.
- [Convention shared-checkout coordination](../convention/references/development.md#shared-checkout-coordination)
  assigns write scopes; this guide shapes the directories those scopes follow.

<a id="domain-first"></a>

## 2. Domain first

- A domain is one product capability named in the product's own vocabulary (`queue`,
  `history`, `billing`), not a technical role (`utils`, `services`, `controllers`).
- Separate runtime environments first (client and server, host and webview, plugin and
  extension). Inside each environment, group by domain; place technical layers inside the
  domain directory only when a domain grows large enough to need them.
- Use the same domain name in every environment that implements it, so related paths are
  found by name (`src/modules/queue/`, `static/js/queue/`, `runtime/queue/`).
- A domain directory owns everything that changes with it: code, styles, assets, fixtures and
  domain-scoped tests. Tests may mirror the source tree instead when the toolchain requires a
  separate test root; mirror with the same domain names.

<a id="boundaries"></a>

## 3. Boundaries between domains

- Each domain exposes one public entry (`index.ts`, `__init__.py` or an equivalent). Other
  domains import only that entry, never internal files.
- Shared code lives in one lower layer (`common/`, `contracts/`, `shared/`) and holds only
  vocabulary, contracts, types and generic utilities. It holds no domain decisions and imports
  no domain. Move code there only when two or more domains need the same thing.
- Dependencies point one way: domains depend on the shared layer and on other domains'
  public entries, without cycles. Prefer events, contracts or data passed by the caller over
  direct calls between sibling domains.
- Enforce the rules with a check. Record existing violations in a baseline that may only
  shrink, so new code cannot add violations while old ones are being removed.

<a id="parallel-hot-spots"></a>

## 4. Avoid shared hot spots

A file every domain must edit serializes parallel work. Remove such files where possible.

| Hot spot | Domain-split form |
|---|---|
| Central list of routes, commands, menus, skills or script tags | Each domain registers itself, or the list is generated or discovered from the domain directories; at most one name per line when a central list must remain |
| One large localization or style file | One file per domain, combined by the build or loader |
| One large entry file that wires everything | Thin entry that calls each domain's own setup |
| One enumeration repeated in several places | One constant in the shared layer, imported everywhere |
| Shared configuration edited per feature | Per-domain configuration fragments merged at load |

- Keep files small enough for one owner. Split a file when it passes the project's size cap
  (800 lines when the project sets none) or when two concurrent tasks repeatedly need it.
  Split along domain lines, not into arbitrary numbered parts.
- When a hot spot cannot be removed, keep its entries one per line and sorted, so parallel
  edits merge as separate lines, and give edits to it to one Work in sequence.

<a id="placing-new-code"></a>

## 5. Placing new code

1. Name the domain the change belongs to. If it is a new capability, create a new domain
   directory with its public entry instead of growing a neighbor.
2. Put the code in that domain, in the environment that owns the decision (for example, the
   component that owns the state and rules, not the one that only displays them).
3. If the code is needed by a second domain, expose it through the owning domain's entry; move
   it to the shared layer only when it carries no domain decision.
4. Add or update the domain's tests beside it or in the mirrored test path.
5. Update the boundary check baseline only to lower it.

<a id="splitting-domains"></a>

## 6. Splitting and moving

- Split a domain when parallel tasks keep colliding inside it, when it holds unrelated
  capabilities, or when its files pass the size cap. Name each part as its own domain.
- Move code without changing behavior. Pin external behavior first (characterization or
  contract tests), then move one domain at a time and keep the tests passing after each move.
- Preserve external contracts while moving: command paths and arguments, message names and
  shapes, storage keys and file formats, and package or install paths. Leave a re-export at
  the old location when other code still imports it, and remove it once nothing does.
- Record each move in the project's plan or architecture Document when the project keeps one.

<a id="parallel-assignment"></a>

## 7. Assigning parallel work

- Give each Work one or more whole domain directories as its write scope. Reads may overlap.
- Sequence work that must change the shared layer, a remaining hot spot or a public entry
  that other running Work import.
- When a task spans several domains, split it into one part per domain plus an integration
  step that runs after the parts.
