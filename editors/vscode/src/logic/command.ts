/** Command lines, and running `anyorder test`. */
import { ChildProcess, spawn, spawnSync } from "node:child_process";

/** The report goes to a file, which is UTF-8 everywhere; a pipe is not on Windows. */
export function testArgs(output: string, extra: string[], target: string | null): string[] {
  return ["-m", "anyorder", "test", "--format", "json", "-o", output, ...extra, ...(target === null ? [] : [target])];
}

export type Shell = "posix" | "powershell" | "cmd";

export function shellOf(path: string, platform: string): Shell {
  const name = path.split(/[\\/]/).pop()!.toLowerCase().replace(/\.exe$/, "");
  if (name === "pwsh" || name === "powershell") return "powershell";
  if (name === "cmd") return "cmd";
  return name || platform !== "win32" ? "posix" : "powershell";
}

/**
 * The report's command, run by the interpreter that found the failure: `pytest` alone may be
 * another one, or not on PATH. Null if the text can't be typed into a terminal as one command.
 */
export function terminalCommand(repro: string, interpreter: string | null, shell: Shell): string | null {
  // eslint-disable-next-line no-control-regex
  if (!repro.trim() || /[\u0000-\u001f\u007f]/.test(repro)) return null;
  const tool = /^(pytest|anyorder)(?= )/.exec(repro)?.[1];
  if (!tool || !interpreter) return repro;
  return `${quote(interpreter, shell)} -m ${repro}`;
}

function quote(path: string, shell: Shell): string {
  if (/^[\w@%+=:,./-]+$/.test(path) || (shell !== "posix" && /^[\w:\\./-]+$/.test(path))) return path;
  if (shell === "powershell") return `& '${path.replace(/'/g, "''")}'`;
  if (shell === "cmd") return `"${path}"`;
  return `'${path.replace(/'/g, `'\\''`)}'`;
}

export interface RunResult {
  /** Null if it was stopped. */
  code: number | null;
  /** The end of what it printed */
  output: string;
}

export interface Running {
  done: Promise<RunResult>;
  stop(): void;
}

export function run(command: string, args: string[], cwd: string, onOutput: (text: string) => void): Running {
  const windows = process.platform === "win32";
  // Its own process group, so that stopping it also stops pytest and pytest's workers.
  const child = spawn(command, args, {
    cwd, detached: !windows, windowsHide: true, stdio: ["ignore", "pipe", "pipe"],
  });
  let stopped = false;
  const done = new Promise<RunResult>((resolve, reject) => {
    let output = "";
    const collect = (s: string) => {
      output = (output + s).slice(-100_000);
      onOutput(s);
    };
    child.stdout.setEncoding("utf8").on("data", collect);
    child.stderr.setEncoding("utf8").on("data", collect);
    child.on("error", reject);
    child.on("close", (code) => resolve({ code: stopped ? null : (code ?? 2), output }));
  });
  return {
    done,
    stop: () => {
      stopped = true;
      kill(child, windows);
    },
  };
}

function kill(child: ChildProcess, windows: boolean): void {
  if (child.pid === undefined || child.exitCode !== null) return;
  if (windows) {
    spawnSync("taskkill", ["/pid", String(child.pid), "/t", "/f"], { windowsHide: true });
    return;
  }
  try {
    process.kill(-child.pid, "SIGTERM");
  } catch {
    // It ended in the meantime.
  }
}

/** What to tell the user when a run gave no report. */
export function problem(output: string, interpreter: string): string {
  const missing = /No module named '?(anyorder|pytest)\b/.exec(output)?.[1];
  if (missing || output.includes("pytest is not installed here")) {
    return `${missing ?? "pytest"} is not installed for ${interpreter}. Install it there, or set anyorder.interpreter.`;
  }
  const said = output.trim().split(/\r?\n/).reverse().find((l) => /^(anyorder|ERROR|E |\w*Error)\b/.test(l));
  return `Anyorder could not finish${said ? `: ${said.slice(0, 200)}` : "."}`;
}
