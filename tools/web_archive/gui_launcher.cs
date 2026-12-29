using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

[assembly: AssemblyTitle("Memory")]
[assembly: AssemblyProduct("Memory")]
[assembly: AssemblyDescription("Memory Local AI Memory Launcher")]

namespace MemoryLauncher {
    internal static class Program {
        private static bool IsZh() {
            string envLang = (Environment.GetEnvironmentVariable("MEMORY_LANG") ?? "").Trim();
            if (envLang.StartsWith("en", StringComparison.OrdinalIgnoreCase)) return false;
            if (envLang.StartsWith("zh", StringComparison.OrdinalIgnoreCase)) return true;
            return CultureInfo.CurrentUICulture.Name.StartsWith("zh", StringComparison.OrdinalIgnoreCase);
        }

        private static string QuoteArg(string arg) {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return arg;
            return "\"" + arg.Replace("\"", "\\\"") + "\"";
        }

        [STAThread]
        private static int Main(string[] args) {
            string appDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location) ?? AppDomain.CurrentDomain.BaseDirectory;
            string exe = Path.Combine(appDir, "Memory.exe");
            if (!File.Exists(exe)) {
                MessageBox.Show(
                    IsZh() ? "未找到 Memory.exe 主程序，请重新运行安装或更新程序。"
                           : "Memory.exe could not be found. Run the Memory installer or updater to repair.",
                    "Memory",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }
            var sb = new StringBuilder();
            if (args.Length == 0) {
                sb.Append("--open");
            } else {
                for (int i = 0; i < args.Length; i++) {
                    if (i > 0) sb.Append(' ');
                    sb.Append(QuoteArg(args[i]));
                }
            }
            var psi = new ProcessStartInfo {
                FileName = exe,
                WorkingDirectory = appDir,
                Arguments = sb.ToString(),
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            try {
                Process.Start(psi);
                return 0;
            } catch (Exception ex) {
                MessageBox.Show(
                    (IsZh() ? "无法启动 Memory：\n" : "Could not launch Memory:\n") + ex.Message,
                    "Memory",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error
                );
                return 1;
            }
        }
    }
}
