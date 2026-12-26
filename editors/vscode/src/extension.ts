/** The part that talks to VS Code. Everything that can be decided without it is in logic/. */
import * as fs from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import * as vscode from "vscode";
import { problem, run, shellOf, terminalCommand, testArgs } from "./logic/command";
import { ignoreFix, orderFix, QuickFix } from "./logic/edits";
import { lineOfTest, splitNodeId, testAt } from "./logic/nodeids";
import { breaking, hover, message } from "./logic/present";
import { Cause, causes, Culprit, EMPTY, merge, moved, parseReport, Report, samePlace, summary } from "./logic/report";
import { anchor, Anchor, follow } from "./logic/stale";

/** One culprit line on screen. */
interface Mark {
  uri: vscode.Uri;
  folder: vscode.WorkspaceFolder;
  culprit: Culprit;
  cause: Cause;
  anchor: Anchor;
  related: vscode.DiagnosticRelatedInformation[];
}

const PYTHON: vscode.DocumentSelector = { language: "python" };

export function activate(context: vscode.ExtensionContext): void {
  const view = new Results();
  const runner = new Runner(view);
  const reports = new ReportFiles(view);
  const command = (name: string, action: (...args: never[]) => unknown) =>
    vscode.commands.registerCommand(`anyorder.${name}`, action);

  context.subscriptions.push(
    view, runner, reports,
    command("testWorkspace", () => runner.testWorkspace()),
    command("testFile", () => runner.testEditor(false)),
    command("testAtCursor", () => runner.testEditor(true)),
    command("loadReport", () => reports.pick()),
    command("copyRepro", async (mark?: Mark) => copyRepro(mark ?? (await view.choose()))),
    command("runRepro", async (mark?: Mark) => runRepro(mark ?? (await view.choose()))),
    command("clear", () => view.clear()),
    command("showOutput", () => runner.output.show()),
    vscode.languages.registerHoverProvider(PYTHON, view),
    vscode.languages.registerCodeActionsProvider(PYTHON, view, {
      providedCodeActionKinds: [vscode.CodeActionKind.QuickFix],
    }),
  );
  void reports.loadAll();
}

// -- what is on screen ---------------------------------------------------------------------

class Results implements vscode.HoverProvider, vscode.CodeActionProvider, vscode.Disposable {
  private readonly reports = new Map<string, Report>();
  private marks: Mark[] = [];
  private updates: Promise<void> = Promise.resolve();
  private readonly diagnostics = vscode.languages.createDiagnosticCollection("anyorder");
  private readonly status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left);
  private readonly files = vscode.workspace.createFileSystemWatcher("**/*.py", true);
  private readonly subscriptions: vscode.Disposable[];

  constructor() {
    this.status.command = "workbench.actions.view.problems";
    this.subscriptions = [
      this.diagnostics, this.status, this.files,
      vscode.workspace.onDidChangeTextDocument((e) => this.edited(e)),
      vscode.workspace.onDidOpenTextDocument((d) => this.reread(d.uri, d.getText())),
      this.files.onDidChange((uri) => this.changedOnDisk(uri)),
      this.files.onDidDelete((uri) => this.reread(uri, "")),
      vscode.workspace.onDidChangeWorkspaceFolders((e) => e.removed.forEach((f) => this.set(f, null))),
    ];
  }

  dispose(): void {
    this.subscriptions.forEach((s) => s.dispose());
  }

  /** The results of a folder, with the line numbers that edits have led to since. */
  report(folder: vscode.WorkspaceFolder): Report {
    const report = this.reports.get(folder.uri.toString()) ?? EMPTY;
    const marks = this.live().filter((m) => m.folder.uri.toString() === folder.uri.toString());
    return moved(report, (c) => {
      const mark = marks.find((m) => samePlace(m.culprit, c));
      return mark ? lineOf(mark) + 1 : c.line;
    });
  }

  /** Replace the results of one folder. Null: it has none. */
  set(folder: vscode.WorkspaceFolder, report: Report | null): Promise<void> {
    const key = folder.uri.toString();
    if (report) this.reports.set(key, report);
    else this.reports.delete(key);
    // One after the other, so that an older report can't finish last.
    this.updates = this.updates.then(async () => {
      const fresh = this.reports.get(key) === (report ?? undefined) && report ? await marksOf(folder, report) : [];
      this.marks = [...this.marks.filter((m) => m.folder.uri.toString() !== key), ...fresh];
      // A document can have changed while the files were read.
      for (const d of vscode.workspace.textDocuments) this.refollow(d.uri, [], d.getText());
      this.show();
    }).catch((e) => console.error("anyorder:", e));
    return this.updates;
  }

  clear(): void {
    for (const f of vscode.workspace.workspaceFolders ?? []) void this.set(f, null);
  }

  private edited(e: vscode.TextDocumentChangeEvent): void {
    if (!e.contentChanges.length) return;
    const changes = e.contentChanges.map(({ range: r, text }) => ({
      startLine: r.start.line, startChar: r.start.character, endLine: r.end.line, endChar: r.end.character, text,
    }));
    if (this.refollow(e.document.uri, changes, e.document.getText())) this.show(e.document.uri);
  }

  private reread(uri: vscode.Uri, text: string): void {
    if (this.refollow(uri, [], text)) this.show(uri);
  }

  private async changedOnDisk(uri: vscode.Uri): Promise<void> {
    if (openDocument(uri) || !this.at(uri).length) return;
    this.reread(uri, (await readText(uri)) ?? "");
  }

  private refollow(uri: vscode.Uri, changes: Parameters<typeof follow>[1], text: string): boolean {
    const marks = this.at(uri);
    for (const m of marks) m.anchor = follow(m.anchor, changes, text);
    return marks.length > 0;
  }

  private at(uri: vscode.Uri): Mark[] {
    return this.marks.filter((m) => m.uri.toString() === uri.toString());
  }

  private live(): Mark[] {
    return this.marks.filter((m) => m.anchor.live);
  }

  private show(only?: vscode.Uri): void {
    const byFile = new Map<string, Mark[]>(only ? [[only.toString(), []]] : []);
    for (const m of this.live()) {
      const key = m.uri.toString();
      if (!only || key === only.toString()) byFile.set(key, [...(byFile.get(key) ?? []), m]);
    }
    if (!only) this.diagnostics.clear();
    for (const marks of byFile.values()) if (marks.length) this.diagnostics.set(marks[0].uri, marks.map(diagnostic));
    if (only && !byFile.get(only.toString())!.length) this.diagnostics.delete(only);

    const lines = new Set(this.live().map((m) => `${m.uri}:${lineOf(m)}`)).size;
    this.status.text = `$(arrow-swap) ${lines} order-dependent ${lines === 1 ? "line" : "lines"}`;
    this.status.tooltip = "Anyorder: lines that rely on an order nobody promised";
    if (lines) this.status.show();
    else this.status.hide();
  }

  private on(document: vscode.TextDocument, range: vscode.Range): Mark[] {
    return this.at(document.uri).filter((m) => m.anchor.live && range.start.line <= lineOf(m) && lineOf(m) <= range.end.line);
  }

  provideHover(document: vscode.TextDocument, position: vscode.Position): vscode.Hover | undefined {
    const marks = this.on(document, new vscode.Range(position, position)).filter((m) => rangeOf(m).contains(position));
    const kinds = [...new Set(marks.map((m) => m.culprit.kind))];
    return kinds.length ? new vscode.Hover(kinds.map((k) => new vscode.MarkdownString(hover(k)))) : undefined;
  }

  provideCodeActions(document: vscode.TextDocument, range: vscode.Range): vscode.CodeAction[] {
    const actions: vscode.CodeAction[] = [];
    const text = document.getText();
    const add = (mark: Mark, fix: QuickFix | null, preferred: boolean) => {
      if (!fix || actions.some((a) => a.title === fix.title)) return;
      const action = new vscode.CodeAction(fix.title, vscode.CodeActionKind.QuickFix);
      action.edit = new vscode.WorkspaceEdit();
      for (const e of fix.edits) {
        const place = new vscode.Range(document.positionAt(e.start), document.positionAt(e.end));
        action.edit.replace(document.uri, place, e.text);
      }
      action.diagnostics = [diagnostic(mark)];
      action.isPreferred = preferred;
      actions.push(action);
    };
    const marks = this.on(document, range);
    for (const m of marks) {
      const { kind, detail } = m.culprit;
      add(m, orderFix(text, { kind, detail, line: lineOf(m) }), kind.startsWith("fs."));
    }
    for (const m of marks) {
      if (!reproOf(m)) continue;
      const commands: [string, string][] = [["copyRepro", "Copy command that reproduces the failure"]];
      if (vscode.workspace.isTrusted) commands.unshift(["runRepro", "Reproduce the failure in a terminal"]);
      for (const [name, title] of commands) {
        if (actions.some((a) => a.title === title)) continue;
        const action = new vscode.CodeAction(title, vscode.CodeActionKind.QuickFix);
        action.command = { command: `anyorder.${name}`, title, arguments: [m] };
        action.diagnostics = [diagnostic(m)];
        actions.push(action);
      }
    }
    for (const m of marks) add(m, ignoreFix(text, lineOf(m)), false);
    return actions;
  }

  /** The result at the cursor, or one that the user picks. */
  async choose(): Promise<Mark | undefined> {
    const editor = vscode.window.activeTextEditor;
    const [here] = editor ? this.on(editor.document, editor.selection) : [];
    if (here) return here;
    const marks = this.live().filter(reproOf);
    if (!marks.length) void vscode.window.showInformationMessage("Anyorder has no failure to reproduce.");
    if (marks.length < 2) return marks[0];
    const items = marks.map((mark) => ({
      mark, label: mark.cause.findings[0].target,
      description: `${vscode.workspace.asRelativePath(mark.uri)}:${lineOf(mark) + 1}`, detail: mark.culprit.source,
    }));
    return (await vscode.window.showQuickPick(items, { placeHolder: "Which failure?", matchOnDescription: true }))?.mark;
  }
}

const lineOf = (m: Mark): number => m.anchor.start + m.anchor.offset;

function rangeOf(m: Mark): vscode.Range {
  const { column, lines, offset } = m.anchor;
  return new vscode.Range(lineOf(m), column, lineOf(m), column + lines[offset].length);
}

function diagnostic(m: Mark): vscode.Diagnostic {
  const level = m.cause.findings.some((f) => f.confirmed) ? vscode.DiagnosticSeverity.Warning : vscode.DiagnosticSeverity.Information;
  const d = new vscode.Diagnostic(rangeOf(m), message(m.culprit, m.cause), level);
  d.source = "anyorder";
  d.code = m.culprit.kind;
  d.relatedInformation = m.related;
  return d;
}

async function marksOf(folder: vscode.WorkspaceFolder, report: Report): Promise<Mark[]> {
  const texts = new Map<string, Promise<string | null>>();
  const text = (uri: vscode.Uri) => {
    const key = uri.toString();
    if (!texts.has(key)) texts.set(key, readText(uri));
    return texts.get(key)!;
  };
  const locate = (file: string) => vscode.Uri.file(path.resolve(folder.uri.fsPath, file));

  const marks: Mark[] = [];
  for (const cause of causes(report.findings)) {
    const tests: vscode.DiagnosticRelatedInformation[] = [];
    for (const b of breaking(cause)) {
      const { file, names } = splitNodeId(b.target);
      const uri = locate(file);
      const content = await text(uri);
      const place = content === null ? null : new vscode.Position(lineOfTest(content, names), 0);
      // Without a file of that name, as for a script, the link goes to the line itself.
      const own = cause.culprits[0];
      tests.push(new vscode.DiagnosticRelatedInformation(
        place ? new vscode.Location(uri, place) : new vscode.Location(locate(own.file), new vscode.Position(own.line - 1, 0)),
        b.message,
      ));
    }
    for (const culprit of cause.culprits) {
      const uri = locate(culprit.file);
      const content = await text(uri);
      const place = content === null ? null : anchor(content, culprit.line - 1, culprit.source);
      if (!place) continue;
      const others = cause.culprits.filter((c) => c !== culprit).map((c) => new vscode.DiagnosticRelatedInformation(
        new vscode.Location(locate(c.file), new vscode.Position(c.line - 1, 0)), `Only together with this line: ${c.source}`,
      ));
      marks.push({ uri, folder, culprit, cause, anchor: place, related: [...tests, ...others] });
    }
  }
  return marks;
}

const openDocument = (uri: vscode.Uri): vscode.TextDocument | undefined =>
  vscode.workspace.textDocuments.find((d) => d.uri.toString() === uri.toString());

async function readText(uri: vscode.Uri): Promise<string | null> {
  const open = openDocument(uri);
  if (open) return open.getText();
  try {
    return await fs.readFile(uri.fsPath, "utf8");
  } catch {
    return null;
  }
}

// -- running tests -------------------------------------------------------------------------

class Runner implements vscode.Disposable {
  readonly output = vscode.window.createOutputChannel("Anyorder");
  private busy = false;

  constructor(private readonly results: Results) {}

  dispose(): void {
    this.output.dispose();
  }

  async testWorkspace(): Promise<void> {
    const editor = vscode.window.activeTextEditor;
    const folders = vscode.workspace.workspaceFolders ?? [];
    const current = editor && vscode.workspace.getWorkspaceFolder(editor.document.uri);
    const folder = current ?? (folders.length > 1 ? await vscode.window.showWorkspaceFolderPick() : folders[0]);
    if (folder) await this.test(folder, null);
    else if (!folders.length) void vscode.window.showWarningMessage("Open the folder that has your tests first.");
  }

  async testEditor(atCursor: boolean): Promise<void> {
    const editor = vscode.window.activeTextEditor;
    const folder = editor && vscode.workspace.getWorkspaceFolder(editor.document.uri);
    if (!editor || !folder) {
      void vscode.window.showWarningMessage("Open a test file of your workspace first.");
      return;
    }
    const file = path.relative(folder.uri.fsPath, editor.document.uri.fsPath).split(path.sep).join("/");
    if (!atCursor) return this.test(folder, file);
    const name = testAt(editor.document.getText(), editor.selection.active.line);
    if (name) return this.test(folder, `${file}::${name}`);
    void vscode.window.showWarningMessage("There is no test at the cursor.");
  }

  private async test(folder: vscode.WorkspaceFolder, target: string | null): Promise<void> {
    if (!vscode.workspace.isTrusted) {
      void vscode.window.showWarningMessage("Running tests needs a trusted workspace.");
      return;
    }
    if (this.busy) {
      void vscode.window.showInformationMessage("Anyorder is already running.");
      return;
    }
    this.busy = true;
    try {
      await vscode.workspace.saveAll(false);
      const title = `Anyorder: ${target ?? folder.name}`;
      await vscode.window.withProgress(
        { location: vscode.ProgressLocation.Notification, title, cancellable: true },
        (_, cancel) => this.execute(folder, target, cancel),
      );
    } catch (e) {
      const { code, path: file, message: text } = e as NodeJS.ErrnoException;
      this.complain(code === "ENOENT" && file ? `There is no Python at ${file}. Set anyorder.interpreter.` : `Anyorder could not start: ${text}`);
    } finally {
      this.busy = false;
    }
  }

  private async execute(folder: vscode.WorkspaceFolder, target: string | null, cancel: vscode.CancellationToken): Promise<void> {
    const python = await interpreterFor(folder);
    const extra = vscode.workspace.getConfiguration("anyorder", folder).get<string[]>("args", []);
    const temp = await fs.mkdtemp(path.join(os.tmpdir(), "anyorder-"));
    try {
      const file = path.join(temp, "report.json");
      const args = testArgs(file, extra, target);
      this.output.appendLine(`\n> ${[python, ...args].join(" ")}`);
      const running = run(python, args, folder.uri.fsPath, (s) => this.output.append(s));
      cancel.onCancellationRequested(() => running.stop());
      if (cancel.isCancellationRequested) running.stop();
      const { code, output } = await running.done;
      if (code === null) return;
      const text = await fs.readFile(file, "utf8").catch(() => null);
      if (text === null) return this.complain(problem(output, python));
      const report = parseReport(text);
      // With code 2 pytest stopped early: what it did not reach is still as it was.
      if (code === 2 && !report.findings.length) return this.complain(problem(output, python));
      await this.results.set(folder, merge(this.results.report(folder), report, target));
      void vscode.window.setStatusBarMessage(`Anyorder: ${summary(report)}`, 15_000);
      if (!report.findings.length) void vscode.window.showInformationMessage(`Anyorder: ${summary(report)}`);
    } finally {
      await fs.rm(temp, { recursive: true, force: true });
    }
  }

  private complain(text: string): void {
    this.output.appendLine(text);
    void vscode.window.showErrorMessage(text, "Show Output").then((answer) => answer && this.output.show());
  }
}

async function interpreterFor(folder: vscode.WorkspaceFolder): Promise<string> {
  const set = vscode.workspace.getConfiguration("anyorder", folder).get<string>("interpreter", "").trim();
  if (set) {
    const full = set.replace(/^~(?=[\\/])/, os.homedir()).replaceAll("${workspaceFolder}", folder.uri.fsPath);
    // A bare name is looked up on PATH; anything with a slash belongs to the folder.
    return /[\\/]/.test(full) ? path.resolve(folder.uri.fsPath, full) : full;
  }
  const windows = process.platform === "win32";
  const chosen = await fromPythonExtension(folder);
  if (chosen) return chosen;
  for (const name of [".venv", "venv"]) {
    const python = path.join(folder.uri.fsPath, name, ...(windows ? ["Scripts", "python.exe"] : ["bin", "python"]));
    if (await fs.access(python).then(() => true, () => false)) return python;
  }
  return windows ? "python" : "python3";
}

/** The parts of the Python extension's API that are used here. */
interface PythonApi {
  environments?: {
    getActiveEnvironmentPath(resource: vscode.Uri): { path: string };
    resolveEnvironment(env: { path: string }): Promise<{ executable?: { uri?: vscode.Uri } } | undefined>;
  };
}

async function fromPythonExtension(folder: vscode.WorkspaceFolder): Promise<string | null> {
  const extension = vscode.extensions.getExtension<PythonApi>("ms-python.python");
  if (!extension) return null;
  try {
    const { environments } = extension.isActive ? extension.exports : await extension.activate();
    const active = environments?.getActiveEnvironmentPath(folder.uri);
    const environment = active && (await environments!.resolveEnvironment(active));
    return environment?.executable?.uri?.fsPath ?? null;
  } catch {
    return null;
  }
}

// -- reproducing ---------------------------------------------------------------------------

const reproOf = (m: Mark): string => m.cause.findings[0].repro;

async function commandFor(mark: Mark): Promise<string | null> {
  const python = await interpreterFor(mark.folder);
  return terminalCommand(reproOf(mark), python, shellOf(vscode.env.shell, process.platform));
}

async function copyRepro(mark: Mark | undefined): Promise<void> {
  const command = mark && (await commandFor(mark));
  if (!command) return;
  await vscode.env.clipboard.writeText(command);
  void vscode.window.setStatusBarMessage("Anyorder: command copied", 5000);
}

/** Types the command and leaves Enter to the user: a report file can come from anywhere. */
async function runRepro(mark: Mark | undefined): Promise<void> {
  const command = mark && vscode.workspace.isTrusted && (await commandFor(mark));
  if (!command) return;
  const terminal = vscode.window.createTerminal({ name: "Anyorder", cwd: mark.folder.uri });
  terminal.show();
  terminal.sendText(command, false);
}

// -- report files --------------------------------------------------------------------------

class ReportFiles implements vscode.Disposable {
  private watchers: vscode.Disposable[] = [];
  private readonly subscriptions: vscode.Disposable[];

  constructor(private readonly results: Results) {
    this.subscriptions = [
      vscode.workspace.onDidChangeWorkspaceFolders(() => this.loadAll()),
      vscode.workspace.onDidChangeConfiguration((e) => {
        if (e.affectsConfiguration("anyorder.reportFile")) void this.loadAll();
      }),
    ];
  }

  dispose(): void {
    [...this.watchers, ...this.subscriptions].forEach((s) => s.dispose());
  }

  async loadAll(): Promise<void> {
    this.watchers.forEach((w) => w.dispose());
    this.watchers = [];
    for (const folder of vscode.workspace.workspaceFolders ?? []) {
      const name = vscode.workspace.getConfiguration("anyorder", folder).get<string>("reportFile", "").trim();
      if (!name) continue;
      const uri = vscode.Uri.file(path.resolve(folder.uri.fsPath, name));
      const pattern = new vscode.RelativePattern(vscode.Uri.joinPath(uri, ".."), path.basename(uri.fsPath));
      const watcher = vscode.workspace.createFileSystemWatcher(pattern);
      let timer: NodeJS.Timeout | undefined;
      const soon = () => {
        // The file arrives in pieces; a half written one would not parse.
        clearTimeout(timer);
        timer = setTimeout(() => void this.load(folder, uri, false), 200);
      };
      this.watchers.push(watcher, watcher.onDidCreate(soon), watcher.onDidChange(soon),
        watcher.onDidDelete(() => this.results.set(folder, null)), { dispose: () => clearTimeout(timer) });
      await this.load(folder, uri, false);
    }
  }

  async pick(): Promise<void> {
    const [uri] = (await vscode.window.showOpenDialog({ filters: { JSON: ["json"] }, openLabel: "Load Report" })) ?? [];
    if (!uri) return;
    const folder = vscode.workspace.getWorkspaceFolder(uri) ?? vscode.workspace.workspaceFolders?.[0];
    if (folder) await this.load(folder, uri, true);
    else void vscode.window.showWarningMessage("Open the folder that the report is about first.");
  }

  private async load(folder: vscode.WorkspaceFolder, uri: vscode.Uri, asked: boolean): Promise<void> {
    const text = await fs.readFile(uri.fsPath, "utf8").catch(() => null);
    if (text === null) return;
    try {
      const report = parseReport(text);
      await this.results.set(folder, report);
      void vscode.window.setStatusBarMessage(`Anyorder: ${summary(report)}`, 15_000);
    } catch (e) {
      const what = `Anyorder can't read ${vscode.workspace.asRelativePath(uri)}. ${(e as Error).message}`;
      if (asked) void vscode.window.showErrorMessage(what);
      else void vscode.window.setStatusBarMessage(what, 15_000);
    }
  }
}
