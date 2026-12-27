# Anyorder for VS Code

> **Made with AI:** Unfortunately, this project was largely made by an AI, Anthropic's Claude Opus 5.6, and not written by hand by a person. I know some people are strongly against that, and I'm sorry if that includes you. I'd rather be open about it.

Anyorder reruns passing tests with every result of unspecified order shuffled, and names
the line that relied on it. This extension shows that line in the editor.

![A query without ORDER BY, marked, with the two tests that break](images/screenshot.png)

## Use

Install `anyorder` next to your tests (`pip install anyorder pytest`), then run one of these from the
command palette:

- **Anyorder: Test Workspace**, **Test Current File**, **Test at Cursor**
- **Anyorder: Load JSON Report...**, for a report from elsewhere. `.anyorder.json` in the workspace folder
  is loaded and watched without asking: `pytest --anyorder --anyorder-json=.anyorder.json` writes it.

Each line found gets a warning with the order before and after, the SQL, a fix, and links to the tests that
break. Hover for the explanation. The quick fix menu can

- sort `os.listdir(x)`, `glob.glob(x)` and `x.iterdir()`, or add `maintain_order=True` to a Polars
  `group_by` or `unique`. It is offered only where the edit can be made from the text alone; for example
  not for `next(x.iterdir())`, and never for SQL.
- add `# anyorder: ignore`
- copy the command that reproduces the failure, or type it into a terminal. You press Enter.

A warning goes away once its statement is edited, and comes back on undo. Run the tests again to see
whether the edit helped. A report whose lines no longer match the file is not shown.

## Settings

| Setting | Default | |
| --- | --- | --- |
| `anyorder.interpreter` | empty | Python to use. Empty: the one of the Python extension, then `.venv` or `venv`, then `python3` |
| `anyorder.args` | `[]` | More arguments for `anyorder test`, such as `["--rounds", "5"]` |
| `anyorder.reportFile` | `.anyorder.json` | Report to watch. Empty: none |

## Develop

    npm install
    ANYORDER_PYTHON=/path/to/venv/bin/python npm test
    npm run package        # writes anyorder-0.1.0.vsix
    npm run topics         # after a change in src/anyorder/explain.py

`src/logic` has no VS Code in it and is tested under Node. `src/extension.ts` connects it to the editor.
