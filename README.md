# typer

## Module management commands

All of these work on a project folder containing `typeo.json` (and optionally `typeo_override.json`). Run `dependency -p <path>` afterwards to resolve the changes into the solution/csproj files.

| Command | Purpose |
| --- | --- |
| `modules [-r registry.json]` | JSON list of all modules in `modules.json` (`Author/Name` entries) with their GitHub tag versions |
| `moduleinfo -a author -n name -v version [-c cachePath]` | JSON product description (typeo.json) of a module version, from the module cache or GitHub |
| `dependencies -p <path>` | JSON list of the project's effective dependencies, flagging overrides |
| `adddependency` / `removedependency` | Add, replace or remove an entry in `typeo.json` |
| `update -p <path> [-n name] [-v version]` | Update TypeO dependencies to the latest release or a given version |
| `addoverride -p <path> -n name -l <localModulePath>` | Use a local module checkout instead, stored in `typeo_override.json` |
| `removeoverride -p <path> -n name` | Remove the override |
| `new` | Create a new module or exe project |

Dependency and override strings use the form `Author@Name-Version[;tag]`; local overrides use `Author@Name-<path>;local`.

When a project has `TypeO/cache/modules.json`, `dependency` uses its resolved `Modules`
(`Author`, `Name`, `Version`) as the selected module versions throughout the project graph.
Each module's csproj references use the same selected versions, while dependency tags
and NuGet versions remain unchanged. Solution entries are reconciled against the
resolved project references, repairing stale entries even if an earlier run updated a
csproj without updating its solution. Local selections use a `;local` version suffix.
Without that cache, module versions retain the manifest/override behavior.
Use `dependency -p <path> --ignoreResolvedModules` to resolve the current declarations
without an existing selection, for example after dependencies change.
Reconciliation also keeps or restores every project declared by the solution's
own `typeo.json`, including main, dev and test projects inside `ModulesCache`, and
restores missing project references declared by `depends_on`.

Generation and dependency resolution update NuGet references without restoring each
package separately. Run `dotnet restore` or a normal `dotnet build` after resolving;
builds using `--no-restore` require a separate restore first.

`dependency -p <path> --graphOutput <file>` selects the reachable dependency graph,
downloads missing modules concurrently, generates their projects, and writes the
selection to JSON. `generate -p <path> --prepareGraph` performs the same preparation
after generating the root project. TypeD builds compatible cached modules together;
local modules and customized solutions retain their individual build behavior.
Installers can pass `--resolutionTyperPath <installed typer.py>` to either command
to keep generated pre-build hooks valid after a temporary checkout is removed.

The cache context can be passed explicitly to dependency resolution and module
generation using `--resolvedModules <path>`, also accepted by `generate`. Pre-build
hooks invoke the TypeR checkout performing resolution, but do not retain another
project's cache path. Resolving a project also repairs older pre-build hooks in the
project and its directly referenced cached modules, even without a resolution cache.
The cache must contain one selection per author/module; conflicting entries fail resolution.

After resolving the complete graph, TypeD builds with
`-p:TypeODependenciesResolved=true`. Generated dependency hooks honor this property
so parallel MSBuild projects do not resolve and rewrite each other's dependencies
during compilation. Other pre-build tasks still run. For command-line builds that
must preserve a project's selected versions across the entire module graph, resolve
the project first and pass the same property to `dotnet build`. Without it, each
pre-build hook resolves its own project's dependencies.

## Running tests

From the repository root:

    python -m unittest discover -s tests -t . -b