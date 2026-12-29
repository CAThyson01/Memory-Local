using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Memory Setup")]
[assembly: AssemblyProduct("Memory")]
[assembly: AssemblyDescription("Memory Local AI Memory Installer")]

namespace MemorySetup {
    internal sealed class BoundedStream : Stream {
        private readonly Stream _inner;
        private readonly long _offset;
        private readonly long _length;
        private long _pos;

        public BoundedStream(Stream inner, long offset, long length) {
            _inner = inner;
            _offset = offset;
            _length = length;
            _pos = 0;
            _inner.Seek(_offset, SeekOrigin.Begin);
        }

        public override bool CanRead { get { return true; } }
        public override bool CanSeek { get { return true; } }
        public override bool CanWrite { get { return false; } }
        public override long Length { get { return _length; } }
        public override long Position {
            get { return _pos; }
            set { Seek(value, SeekOrigin.Begin); }
        }

        public override int Read(byte[] buffer, int offset, int count) {
            long remaining = _length - _pos;
            if (remaining <= 0) return 0;
            if (count > remaining) count = (int)remaining;
            _inner.Seek(_offset + _pos, SeekOrigin.Begin);
            int read = _inner.Read(buffer, offset, count);
            _pos += read;
            return read;
        }

        public override long Seek(long offset, SeekOrigin origin) {
            long next;
            if (origin == SeekOrigin.Begin) next = offset;
            else if (origin == SeekOrigin.Current) next = _pos + offset;
            else if (origin == SeekOrigin.End) next = _length + offset;
            else throw new ArgumentOutOfRangeException("origin");
            if (next < 0 || next > _length) throw new ArgumentOutOfRangeException("offset");
            _pos = next;
            return _pos;
        }

        public override void Flush() { }
        public override void SetLength(long value) { throw new NotSupportedException(); }
        public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }
    }

    internal static class Program {
        private static readonly byte[] Magic = Encoding.ASCII.GetBytes("MEMSFX01");

        [DllImport("user32.dll")]
        private static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("user32.dll")]
        private static extern uint GetDpiForSystem();

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern uint PrivateExtractIcons(
            string szFileName, int nIconIndex, int cxIcon, int cyIcon,
            IntPtr[] phicon, uint[] piconid, uint nIcons, uint flags);

        [DllImport("user32.dll")]
        private static extern bool DestroyIcon(IntPtr hIcon);

        private static Bitmap ExtractHiDpiIconBitmap(string exePath, int sizePx) {
            try {
                IntPtr[] handles = new IntPtr[1];
                uint[] ids = new uint[1];
                uint count = PrivateExtractIcons(exePath, 0, sizePx, sizePx, handles, ids, 1, 0);
                if (count > 0 && handles[0] != IntPtr.Zero) {
                    try {
                        using (var ico = Icon.FromHandle(handles[0])) {
                            return ico.ToBitmap();
                        }
                    } finally {
                        DestroyIcon(handles[0]);
                    }
                }
            } catch { }
            try {
                using (var fallback = Icon.ExtractAssociatedIcon(exePath)) {
                    if (fallback != null) {
                        using (var sized = new Icon(fallback, sizePx, sizePx)) {
                            return sized.ToBitmap();
                        }
                    }
                }
            } catch { }
            return null;
        }

        private static string FindExistingInstallRoot() {
            try {
                using (var key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\MemoryDesktop")) {
                    if (key != null) {
                        var loc = key.GetValue("InstallLocation") as string;
                        if (!string.IsNullOrEmpty(loc) && File.Exists(Path.Combine(loc, ".memory-desktop"))) {
                            return loc;
                        }
                    }
                }
            } catch { }
            string[] hostKeys = new[] {
                @"Software\Google\Chrome\NativeMessagingHosts\org.memory.archive",
                @"Software\Microsoft\Edge\NativeMessagingHosts\org.memory.archive"
            };
            for (int i = 0; i < hostKeys.Length; i++) {
                try {
                    using (var key = Registry.CurrentUser.OpenSubKey(hostKeys[i])) {
                        if (key != null) {
                            var manifest = key.GetValue("") as string;
                            if (!string.IsNullOrEmpty(manifest)) {
                                string dataDir = Path.GetDirectoryName(manifest);
                                string candidate = !string.IsNullOrEmpty(dataDir) ? Path.GetDirectoryName(dataDir) : null;
                                if (!string.IsNullOrEmpty(candidate) && File.Exists(Path.Combine(candidate, ".memory-desktop"))) {
                                    return candidate;
                                }
                            }
                        }
                    }
                } catch { }
            }
            try {
                string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
                if (!string.IsNullOrEmpty(local)) {
                    string fallback = Path.Combine(local, "MemoryDesktop");
                    if (File.Exists(Path.Combine(fallback, ".memory-desktop"))) {
                        return fallback;
                    }
                }
            } catch { }
            return null;
        }

        private static bool HasExistingInstall() {
            return FindExistingInstallRoot() != null;
        }

        private static bool IsZh() {
            string envLang = (Environment.GetEnvironmentVariable("MEMORY_LANG") ?? "").Trim();
            if (envLang.StartsWith("en", StringComparison.OrdinalIgnoreCase)) return false;
            if (envLang.StartsWith("zh", StringComparison.OrdinalIgnoreCase)) return true;
            try {
                string root = FindExistingInstallRoot();
                if (!string.IsNullOrEmpty(root)) {
                    string langFile = Path.Combine(Path.Combine(root, "data"), "ui-language");
                    if (File.Exists(langFile)) {
                        string saved = File.ReadAllText(langFile, Encoding.UTF8).Trim();
                        if (saved.StartsWith("en", StringComparison.OrdinalIgnoreCase)) return false;
                        if (saved.StartsWith("zh", StringComparison.OrdinalIgnoreCase)) return true;
                    }
                }
            } catch { }
            return CultureInfo.CurrentUICulture.Name.StartsWith("zh", StringComparison.OrdinalIgnoreCase);
        }

        private static string Ui(string zh, string en) {
            return IsZh() ? zh : en;
        }

        private static void EnableDpi() {
            try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch { }
        }

        private static float GetDpiScale() {
            try {
                uint dpi = GetDpiForSystem();
                if (dpi >= 72 && dpi <= 480) return Math.Max(1.0f, Math.Min(2.5f, dpi / 96.0f));
            } catch { }
            try {
                using (var g = Graphics.FromHwnd(IntPtr.Zero)) {
                    if (g.DpiX >= 72 && g.DpiX <= 480) return Math.Max(1.0f, Math.Min(2.5f, g.DpiX / 96.0f));
                }
            } catch { }
            return 1.0f;
        }

        private static void ExtractSelf(string targetDir, Action<int> onProgress) {
            string selfPath = Assembly.GetExecutingAssembly().Location;
            string fullRoot = Path.GetFullPath(targetDir);
            if (!fullRoot.EndsWith(Path.DirectorySeparatorChar.ToString()))
                fullRoot += Path.DirectorySeparatorChar;
            Directory.CreateDirectory(fullRoot);

            using (var fs = new FileStream(selfPath, FileMode.Open, FileAccess.Read, FileShare.Read)) {
                if (fs.Length < 16) throw new InvalidDataException("Missing installer payload.");
                fs.Seek(fs.Length - 16, SeekOrigin.Begin);
                var trailer = new byte[16];
                if (fs.Read(trailer, 0, 16) != 16) throw new InvalidDataException("Incomplete trailer.");
                for (int i = 0; i < 8; i++) {
                    if (trailer[8 + i] != Magic[i]) throw new InvalidDataException("Invalid installer signature.");
                }
                long zipStart = BitConverter.ToInt64(trailer, 0);
                long zipLen = (fs.Length - 16) - zipStart;
                if (zipStart <= 0 || zipLen <= 0) throw new InvalidDataException("Invalid payload range.");

                using (var bounded = new BoundedStream(fs, zipStart, zipLen))
                using (var archive = new ZipArchive(bounded, ZipArchiveMode.Read)) {
                    long totalBytes = 0;
                    foreach (var e in archive.Entries) totalBytes += Math.Max(1, e.Length);
                    long doneBytes = 0;
                    int lastPct = -1;
                    byte[] buf = new byte[131072];

                    foreach (var entry in archive.Entries) {
                        string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                        if (string.IsNullOrEmpty(rel) || Path.IsPathRooted(rel))
                            throw new InvalidDataException("Unsafe archive path.");
                        string dest = Path.GetFullPath(Path.Combine(fullRoot, rel));
                        if (!dest.StartsWith(fullRoot, StringComparison.OrdinalIgnoreCase))
                            throw new InvalidDataException("Archive path traversal blocked.");
                        if (entry.FullName.EndsWith("/")) {
                            Directory.CreateDirectory(dest);
                            doneBytes += 1;
                            continue;
                        }
                        string parent = Path.GetDirectoryName(dest);
                        if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
                        using (var src = entry.Open())
                        using (var dst = new FileStream(dest, FileMode.Create, FileAccess.Write, FileShare.None)) {
                            int n;
                            while ((n = src.Read(buf, 0, buf.Length)) > 0) {
                                dst.Write(buf, 0, n);
                                doneBytes += n;
                                int pct = totalBytes > 0 ? (int)Math.Min(100, (doneBytes * 100) / totalBytes) : 100;
                                if (pct != lastPct && onProgress != null) {
                                    lastPct = pct;
                                    onProgress(pct);
                                }
                            }
                        }
                        if (entry.Length == 0) doneBytes += 1;
                    }
                    if (onProgress != null) onProgress(100);
                }
            }
        }

        private static string QuoteArg(string arg) {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return arg;
            return "\"" + arg.Replace("\"", "\\\"") + "\"";
        }

        [STAThread]
        private static int Main(string[] args) {
            EnableDpi();
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);

            // Non-interactive verification mode used by automated tests.
            if (args.Length == 2 && args[0] == "--extract-only") {
                try {
                    ExtractSelf(args[1], null);
                    return 0;
                } catch (Exception ex) {
                    Console.Error.WriteLine(ex.Message);
                    return 2;
                }
            }

            bool isUpdate = HasExistingInstall();
            bool quiet = false;
            for (int i = 0; i < args.Length; i++) {
                if (args[i] == "--update") isUpdate = true;
                if (args[i] == "--quiet") quiet = true;
            }

            string tempDir = Path.Combine(Path.GetTempPath(), "MemorySetup-" + Guid.NewGuid().ToString("N").Substring(0, 12));
            Exception error = null;
            if (quiet) {
                try {
                    ExtractSelf(tempDir, null);
                } catch (Exception ex) {
                    error = ex;
                }
            } else {
                float dpiScale = GetDpiScale();
                Func<int, int> S = v => Math.Max(1, (int)Math.Round(v * dpiScale));
                bool zh = IsZh();
                string fontName = zh ? "Microsoft YaHei UI" : "Segoe UI";
                int clientW = S(524);
                var form = new Form {
                    Text = isUpdate
                        ? Ui("Memory · 正在准备更新程序", "Memory · Preparing Update")
                        : Ui("Memory · 正在准备安装程序", "Memory · Preparing Setup"),
                    FormBorderStyle = FormBorderStyle.FixedDialog,
                    StartPosition = FormStartPosition.CenterScreen,
                    MaximizeBox = false,
                    MinimizeBox = false,
                    ControlBox = false,
                    AutoScaleMode = AutoScaleMode.None,
                    BackColor = Color.FromArgb(248, 250, 253),
                    ClientSize = new Size(clientW, S(156)),
                    Font = new Font(fontName, 9.5f),
                };
                string selfExe = Assembly.GetExecutingAssembly().Location;
                try {
                    var winIcon = Icon.ExtractAssociatedIcon(selfExe);
                    if (winIcon != null) form.Icon = winIcon;
                } catch { }

                int textLeft = S(24);
                int iconBottom = S(24);
                int iconPx = S(44);
                Bitmap iconBmp = ExtractHiDpiIconBitmap(selfExe, iconPx);
                if (iconBmp != null) {
                    try {
                        var iconBox = new PictureBox {
                            Size = new Size(iconPx, iconPx),
                            Location = new Point(S(24), S(24)),
                            SizeMode = PictureBoxSizeMode.Zoom,
                            BackColor = Color.Transparent,
                            Image = iconBmp,
                        };
                        form.Controls.Add(iconBox);
                        textLeft = S(24) + iconPx + S(14);
                        iconBottom = iconBox.Bottom;
                    } catch { }
                }

                int textMaxW = Math.Max(S(280), clientW - textLeft - S(24));
                var title = new Label {
                    Text = isUpdate
                        ? Ui("正在准备 Memory 原地更新…", "Preparing Memory in-place update…")
                        : Ui("正在解压 Memory 安装文件…", "Extracting Memory setup files…"),
                    AutoSize = true,
                    MaximumSize = new Size(textMaxW, 0),
                    Font = new Font(fontName, 11f, FontStyle.Bold),
                    ForeColor = Color.FromArgb(24, 28, 36),
                    Location = new Point(textLeft, S(22)),
                };
                form.Controls.Add(title);
                Size titlePref = title.GetPreferredSize(new Size(textMaxW, 0));

                string subMaxText = isUpdate
                    ? Ui("准备完成后将自动进入原地更新，不会重装或删除记录（100%）", "Updater will launch automatically without reinstalling (100%)")
                    : Ui("准备完成后将自动打开一键安装向导，请稍候（100%）", "Setup wizard will launch automatically (100%)");
                var sub = new Label {
                    Text = subMaxText,
                    AutoSize = true,
                    MaximumSize = new Size(textMaxW, 0),
                    ForeColor = Color.FromArgb(92, 102, 118),
                    Location = new Point(textLeft, Math.Max(S(50), S(22) + titlePref.Height + S(6))),
                };
                form.Controls.Add(sub);
                Size subMaxPref = sub.GetPreferredSize(new Size(textMaxW, 0));
                sub.Text = isUpdate
                    ? Ui("准备完成后将自动进入原地更新，不会重装或删除记录（0%）", "Updater will launch automatically without reinstalling (0%)")
                    : Ui("准备完成后将自动打开一键安装向导，请稍候（0%）", "Setup wizard will launch automatically (0%)");

                int contentBottom = Math.Max(iconBottom, sub.Top + subMaxPref.Height);
                int barTop = Math.Max(S(96), contentBottom + S(18));
                var bar = new ProgressBar {
                    Style = ProgressBarStyle.Continuous,
                    Minimum = 0,
                    Maximum = 100,
                    Value = 0,
                    Location = new Point(S(24), barTop),
                    Size = new Size(clientW - S(48), S(22)),
                };
                form.Controls.Add(bar);
                form.ClientSize = new Size(clientW, Math.Max(S(156), bar.Bottom + S(24)));

                form.Shown += async (s, e) => {
                    try {
                        await Task.Run(() => ExtractSelf(tempDir, pct => {
                            try {
                                form.BeginInvoke((Action)(() => {
                                    bar.Value = pct;
                                    sub.Text = isUpdate
                                        ? Ui(
                                            string.Format("准备完成后将自动进入原地更新，不会重装或删除记录（{0}%）", pct),
                                            string.Format("Updater will launch automatically without reinstalling ({0}%)", pct))
                                        : Ui(
                                            string.Format("准备完成后将自动打开一键安装向导，请稍候（{0}%）", pct),
                                            string.Format("Setup wizard will launch automatically ({0}%)", pct));
                                }));
                            } catch { }
                        }));
                    } catch (Exception ex) {
                        error = ex;
                    } finally {
                        form.Close();
                    }
                };
                Application.Run(form);
            }

            if (error != null) {
                try { Directory.Delete(tempDir, true); } catch { }
                if (quiet) {
                    Console.Error.WriteLine(error.Message);
                } else {
                    MessageBox.Show(
                        Ui("安装包解压失败，请重新下载后重试：\n", "Failed to extract installer payload:\n") + error.Message,
                        Ui("Memory 安装程序", "Memory Setup"),
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                }
                return 1;
            }

            string setupExe = Path.Combine(tempDir, "Memory", "Memory.exe");
            if (!File.Exists(setupExe)) {
                try { Directory.Delete(tempDir, true); } catch { }
                if (quiet) {
                    Console.Error.WriteLine("Missing Memory.exe");
                } else {
                    MessageBox.Show(
                        Ui("安装包缺少 Memory.exe 主程序。", "Installer payload is missing Memory.exe."),
                        Ui("Memory 安装程序", "Memory Setup"),
                        MessageBoxButtons.OK,
                        MessageBoxIcon.Error);
                }
                return 1;
            }

            int exitCode = 0;
            try {
                var psi = new ProcessStartInfo {
                    FileName = setupExe,
                    WorkingDirectory = Path.GetDirectoryName(setupExe),
                    UseShellExecute = false,
                    CreateNoWindow = !quiet,
                };
                if (args.Length > 0) {
                    var sb = new StringBuilder();
                    for (int i = 0; i < args.Length; i++) {
                        if (i > 0) sb.Append(' ');
                        sb.Append(QuoteArg(args[i]));
                    }
                    psi.Arguments = sb.ToString();
                }
                using (var proc = Process.Start(psi)) {
                    if (proc != null) {
                        proc.WaitForExit();
                        exitCode = proc.ExitCode;
                    }
                }
            } finally {
                try { Directory.Delete(tempDir, true); } catch { }
            }
            return exitCode;
        }
    }
}
