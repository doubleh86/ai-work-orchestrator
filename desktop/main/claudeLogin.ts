import { Buffer } from "node:buffer";
import { execFile, spawn } from "node:child_process";

const loginLaunchError = "Claude 로그인 터미널을 열지 못했습니다. 터미널에서 claude auth login을 실행해 주세요.";
const encodePowerShell = (command: string) => Buffer.from(command, "utf16le").toString("base64");

/** Only the official interactive login action can be opened by the renderer. */
export function claudeLoginCommand(platform: string, selectedExecutable = ""): { executable: string; args: string[] } {
  if (platform === "win32") {
    const login = selectedExecutable ? `& '${selectedExecutable.replaceAll("'", "''")}' auth login` : "claude auth login";
    const loginArguments = `-NoLogo -NoProfile -NoExit -EncodedCommand ${encodePowerShell(login)}`;
    const launch = "$ErrorActionPreference = 'Stop'\n"
      + "Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -WorkingDirectory (Get-Location).ProviderPath "
      + `-WindowStyle Normal -ArgumentList '${loginArguments}'`;
    return { executable: "powershell.exe", args: ["-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encodePowerShell(launch)] };
  }
  if (platform === "darwin") {
    if (selectedExecutable) return { executable: "osascript", args: [
      "-e", "on run argv",
      "-e", 'tell application "Terminal" to do script ((quoted form of item 1 of argv) & " auth login")',
      "-e", "end run", selectedExecutable,
    ] };
    return { executable: "osascript", args: ["-e", 'tell application "Terminal" to do script "claude auth login"'] };
  }
  return { executable: "x-terminal-emulator", args: ["-e", selectedExecutable || "claude", "auth", "login"] };
}

export function openClaudeLogin(cwd: string, selectedExecutable = ""): Promise<boolean> {
  const command = claudeLoginCommand(process.platform, selectedExecutable);
  return new Promise((resolve, reject) => {
    if (process.platform === "win32") {
      // The launcher must create a separate console that Claude can read from and write to.
      execFile(command.executable, command.args, { cwd, windowsHide: true, shell: false, timeout: 10_000 }, error => {
        if (error) reject(new Error(loginLaunchError));
        else resolve(true);
      });
      return;
    }
    const child = spawn(command.executable, command.args, { cwd, stdio: "ignore", detached: true, windowsHide: false, shell: false });
    child.once("error", () => reject(new Error(loginLaunchError)));
    child.once("spawn", () => { child.unref(); resolve(true); });
  });
}
