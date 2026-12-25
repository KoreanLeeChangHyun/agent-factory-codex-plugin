# `artifact.py` usage

Generated from argparse by `distribution/tool_usage.py`; do not edit by hand.
Rules for when and why to run it stay in the owning Skill listed in [SKILL.md](../../SKILL.md).

Every subcommand with options also accepts: `--project-root PROJECT_ROOT`, `--runtime-home RUNTIME_HOME`, `--project-id PROJECT_ID`.

## `create`: Deliver a new artifact as v1; the chat opens it beside the conversation
Required: `--title TITLE`
One of: `--content` | `--content-file` | `--from-file`
- `--type {html,markdown,svg,image,diagram,data,code,text}`: html, markdown, svg, image, diagram (Archify JSON), data (CSV/JSON table or chart spec), code or text; inferred from --from-file
- `--domain {output,media,diagram,data,model,software,interactive,evidence,release,other}`: Artifact domain; defaults from the type (html→interactive, markdown→output, …)
- `--topic TOPIC`: File name stem; defaults to the title
- `--ext EXT`: File extension, required for code (for example .py)
- `--content CONTENT`: The full UTF-8 text of this version (HTML, Markdown, SVG, CSV/JSON, code)
- `--content-file CONTENT_FILE`: A file whose bytes become this version (copied)
- `--from-file FROM_FILE`: An existing file to deliver; a flat docs/artifact file becomes v1 as it is, others are copied
- `--note NOTE`: One line about this version
- `--actor {human}`: Required outside an agent run; the user is the author

## `update`: Add a new version of an artifact; earlier versions stay
Required: `--id ID`
One of: `--content` | `--content-file` | `--from-file`
- `--content CONTENT`: The full UTF-8 text of this version (HTML, Markdown, SVG, CSV/JSON, code)
- `--content-file CONTENT_FILE`: A file whose bytes become this version (copied)
- `--from-file FROM_FILE`: An existing file to deliver; a flat docs/artifact file becomes v1 as it is, others are copied
- `--note NOTE`: One line about what changed
- `--resolves RESOLVES`: Comment id (cmt-…) this version answers; repeatable
- `--actor {human}`: Required outside an agent run; the user is the author

## `list`: List the project's artifacts: records and plain docs/artifact files, newest first
- `--query QUERY`: Words that must all appear in the title, id or path
- `--type {html,markdown,svg,image,diagram,data,code,text,file}`
- `--domain {output,media,diagram,data,model,software,interactive,evidence,release,other}`
- `--agent AGENT`: Only artifacts made in this agent's or owner's conversation
- `--records-only`: Leave out docs/artifact files without a record
- `--limit LIMIT`: At most this many rows; `total` still counts every match

## `show`: Read one artifact: record, chosen version and, for text types, its content
Required: `--id ID`
- `--version VERSION`: Version number; the latest by default
- `--content`: Include the text of text-type versions

## `comment`: Comment on part of a version; returns the request for the source conversation's owner
Required: `--id ID`, `--text TEXT`
- `--version VERSION`: Version the comment is about; the latest by default
- `--excerpt EXCERPT`: The selected text or element the comment is about
- `--selector SELECTOR`: Where the excerpt is (line range or element path)
- `--actor {human}`: Required outside an agent run

## `resolve`: Mark a comment resolved (or open again)
Required: `--id ID`, `--comment COMMENT`
- `--reopen`: Open a resolved comment again
- `--actor {human}`: Required outside an agent run

## `export`: Copy one version to a new file; existing files are never replaced
Required: `--id ID`, `--output OUTPUT`
- `--version VERSION`: Version number; the latest by default
- `--actor {human}`: Required outside an agent run
