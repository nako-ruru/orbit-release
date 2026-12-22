import json
import os
import platform
import subprocess
import sys
import time
import urllib.request
import psutil

from verify_screenshot import verify_connection_code

# === 配置区 ===
WEBDAV_BASE_URL = "http://100.113.111.18:20002/opt/orbit-test/assets"

# 从环境变量获取 release-tag，如果读取不到则默认为 'dev'
# 你可以在 GitHub Actions 中设置环境变量： env: RELEASE_TAG: ${{ github.ref_name }}
RELEASE_TAG = os.environ.get("RELEASE_TAG", "dev")

def verify_orbit_processes():
    # 我们要捕获的目标核心关键字（不带后缀，全小写）
    target_targets = {"orbit", "orbitd"}
    found_procs = []

    print("\n" + "=" * 20 + " 🧬 跨平台守护进程状态审计 " + "=" * 20)

    # 遍历系统当前所有的进程
    for proc in psutil.process_iter(['pid', 'name', 'status', 'username', 'cmdline']):
        try:
            p_info = proc.info
            p_name = p_info['name']
            if not p_name:
                continue

            # 标准化处理：转小写，并剥离 Windows 的 .exe 后缀
            clean_name = p_name.lower().replace('.exe', '')

            if clean_name in target_targets:
                found_procs.append(p_info)
                print(
                    f"📌 [找到目标] PID: {p_info['pid']} | 进程名: {p_name} | 状态: {p_info['status']} | 运行用户: {p_info['username']}")
                if p_info['cmdline']:
                    print(f"   └─ 启动命令: {' '.join(p_info['cmdline'])}")

        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            # 略过无权限访问或在遍历期间消亡的系统级进程
            continue

    print("-" * 67)
    if not found_procs:
        print("❌ 严重警告: 未找到任何运行中的 'orbit' 或 'orbitd' 进程！程序可能已崩溃或未被拉起。")

        # 🧪 兜底线索：如果没找到，打印出当前系统里前 15 个最活跃的进程，看看你的程序是不是变名字了
        print("\n🔍 正在抓取当前系统活跃进程快照（Top 15）供排查参考:")
        count = 0
        for proc in psutil.process_iter(['pid', 'name', 'username']):
            if count < 15:
                print(f"   -> PID: {proc.info['pid']} | {proc.info['name']} ({proc.info['username']})")
                count += 1
    else:
        print(f"🎉 状态确认: 成功捕获到 {len(found_procs)} 个目标进程正在运行。")

    print("=" * 67 + "\n")

def get_system_info():
    """获取格式化后的系统和架构名称"""
    sys_os = platform.system().lower()  # windows, linux, darwin
    arch = platform.machine().lower()  # amd64, x86_64, arm64

    # 统一命名规范
    if sys_os == "darwin":
        sys_os = "darwin"
    elif sys_os == "windows":
        sys_os = "windows"

    if "arm64" in arch or "aarch64" in arch:
        arch = "arm64"
    elif "64" in arch:
        arch = "x86_64"

    return sys_os, arch


def take_screenshot(name):
    """全平台原生截图（无需任何第三方库）"""
    sys_os = platform.system()
    try:
        if sys_os == "Windows":
            # 利用 PowerShell 原生 API 截图
            cmd = (
                "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; "
                "$screen = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                "$bitmap = New-Object System.Drawing.Bitmap $screen.Width, $screen.Height; "
                "$g = [System.Drawing.Graphics]::FromImage($bitmap); "
                "$g.CopyFromScreen($screen.X, $screen.Y, 0, 0, $bitmap.Size); "
                f'$bitmap.Save("{name}", [System.Drawing.Imaging.ImageFormat]::Png)'
            )
            subprocess.run(["powershell", "-Command", cmd], check=True)

        elif sys_os == "Darwin":
            # macOS 原生命令行截图，-x 参数关闭快门声音
            subprocess.run(["screencapture", "-x", name], check=True)

        elif sys_os == "Linux":
            # Linux 使用 scrot 截图
            subprocess.run(["scrot", name], check=True)

        print(f"成功生成本地结果: {name}")
        return True
    except Exception as e:
        print(f"本地结果失败: {e}", file=sys.stderr)
        return False


def dismiss_macos_permission_prompt(attempts=3):
    """Dismiss the macOS local-network permission alert before taking the screenshot."""
    if platform.system() != "Darwin":
        return
    script = r'''
tell application "System Events"
    repeat with p in (every process whose visible is true)
        try
            set pname to name of p
            repeat with w in windows of p
                try
                    if exists (button "Allow" of w) then
                        click button "Allow" of w
                        return "clicked Allow in " & pname
                    end if
                end try
            end repeat
        end try
    end repeat
end tell
return "no Allow button clicked"
'''
    for attempt in range(1, attempts + 1):
        try:
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=20,
            )
            print(
                f"macOS permission prompt dismissal attempt {attempt}: "
                f"stdout={res.stdout.strip()!r} stderr={res.stderr.strip()!r}"
            )
            if "clicked Allow" in res.stdout:
                time.sleep(1)
                return
        except Exception as e:
            print(f"macOS permission prompt dismissal attempt {attempt} failed: {e}", file=sys.stderr)
        time.sleep(1)


def minimize_windows_blocking_windows():
    """Minimize console windows (e.g. HostedComputeAgent) that can cover the Orbit UI."""
    if platform.system() != "Windows":
        return
    script = r'''
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class Win32ShowWindow {
    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@
Get-Process | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object {
    $title = $_.MainWindowTitle
    if ($title -match 'HostedComputeAgent|hosted-compute-agent' -or $_.ProcessName -match 'hosted-compute-agent|cmd|powershell|pwsh|conhost') {
        [Win32ShowWindow]::ShowWindow($_.MainWindowHandle, 6) | Out-Null
        Write-Output ("minimized: " + $_.ProcessName + " " + $title)
    }
}
'''
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
        )
        print(f"Windows window minimize: stdout={res.stdout.strip()!r} stderr={res.stderr.strip()!r}")
    except Exception as e:
        print(f"Windows window minimize failed: {e}", file=sys.stderr)


def upload_to_webdav(local_file, remote_filename):
    """通过 WebDAV PUT 协议上传文件"""
    target_url = f"{WEBDAV_BASE_URL}/{remote_filename}"
    print(f"正在上传至 WebDAV: {target_url}")

    try:
        with open(local_file, "rb") as f:
            file_data = f.read()

        # 构造 WebDAV PUT 请求
        req = urllib.request.Request(
            target_url,
            data=file_data,
            headers={"Content-Type": "image/png"},
            method="PUT",
        )

        with urllib.request.urlopen(req) as response:
            if response.status in [200, 201, 204]:
                print("========================================")
                print(f"🎉 结果上传成功！")
                print("========================================")
                return True
            else:
                print(
                    f"上传响应异常，状态码: {response.status}",
                    file=sys.stderr,
                )
                return False
    except Exception as e:
        print(f"WebDAV 上传失败: {e}", file=sys.stderr)
        return False


def dump_orbit_runtime_logs():
    print("\n" + "=" * 20 + " 📄 Orbit 运行期内部日志全量审计 " + "=" * 20)

    # 动态获取要读取的日志路径
    log_path = os.environ.get("ORBIT_LOG_PATH")

    if not log_path:
        print("❌ 🚨 CI 环境未配置 ORBIT_LOG_PATH 环境变量！")
        return

    print(f"🔍 正在从目标路径读取日志: {log_path}")

    if os.path.exists(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
                if content.strip():
                    print(content)
                else:
                    print("ℹ️ 抓到了日志文件，但内容为空（程序可能尚未打印任何内容）。")
        except Exception as e:
            print(f"❌ 读取日志文件失败: {e}")
    else:
        print(f"❌ 🚨 未找到日志文件！请检查程序是否成功破壳或 init 逻辑是否触发。")

    print("=" * 60 + "\n")


if __name__ == "__main__":
    # 💥 轰出全量日志
    dump_orbit_runtime_logs()
    # 在你的分析逻辑开始前，先给进程做个体检
    verify_orbit_processes()
    sys_os, arch = get_system_info()

    # 拼接目标文件名： {release-tag}-{os}-{arch}.png
    remote_filename = f"{RELEASE_TAG}-{sys_os}-{arch}.png"
    local_tmp_file = "tmp_screenshot.png"

    # 执行截图
    if sys_os == "darwin":
        dismiss_macos_permission_prompt()
    elif sys_os == "windows":
        minimize_windows_blocking_windows()
    if not take_screenshot(local_tmp_file):
        print("❌ 截图失败，终止测试结果校验", file=sys.stderr)
        sys.exit(1)

    # 截图后自动校验：必须由视觉模型从 Orbit UI 的 My Devices 卡片读到连接码
    try:
        verification = verify_connection_code(local_tmp_file)
    except Exception as e:
        verification = {
            "ok": False,
            "status": "verification_error",
            "code": None,
            "error": str(e),
            "attempts": [],
        }

    if verification.get("ok"):
        print(
            f"✅ UI 截图校验通过：连接码={verification.get('code')} "
            f"model={verification.get('model')}"
        )
    else:
        print(
            f"❌ UI 截图校验失败：status={verification.get('status')} "
            f"error={verification.get('error') or verification.get('code')}",
            file=sys.stderr,
        )
    print(
        "视觉校验详情: "
        + json.dumps(verification, ensure_ascii=False, default=str),
        file=sys.stderr if not verification.get("ok") else sys.stdout,
    )

    # 无论校验是否通过都上传截图，便于排查失败现场
    upload_ok = upload_to_webdav(local_tmp_file, remote_filename)

    # 清理本地临时文件
    if os.path.exists(local_tmp_file):
        os.remove(local_tmp_file)

    if not verification.get("ok"):
        sys.exit(1)
    if not upload_ok:
        print("❌ 截图上传 WebDAV 失败，终止流程", file=sys.stderr)
        sys.exit(1)