using System.Diagnostics;
using System.ComponentModel;
using System;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows;
using Forms = System.Windows.Forms;
using Microsoft.Win32;
using MessageBox = System.Windows.MessageBox;

namespace WeldVisionInstaller;

public partial class MainWindow : Window
{
    private const string ProductKey = "CLASER.WeldVision";
    // 必须跟着 csproj 的 <Version> 走：直接读程序集，绝不硬编码 ——
    // 硬编码过一次，升到 1.1.19 后安装器拿自己的载荷去比 1.1.18，直接拒绝安装。
    private static readonly string TargetVersion = DetectVersion();
    private readonly string _tempRoot = Path.Combine(Path.GetTempPath(), "CLASER-WeldVision-Installer-" + Guid.NewGuid().ToString("N"));
    private bool _running;

    private static string DetectVersion()
    {
        var v = Assembly.GetExecutingAssembly().GetName().Version;
        if (v is null || v.Major == 0)
        {
            // 理论上不会发生；宁可显式失败，也不要拿一个猜的版本号去比载荷。
            throw new InvalidOperationException("安装器程序集缺少版本号，无法校验载荷版本。");
        }
        return $"{v.Major}.{v.Minor}.{v.Build}";
    }

    public MainWindow()
    {
        InitializeComponent();
        HeaderVersionLine.Text = $"完整安装包 {TargetVersion}  ·  Windows 10 / 11 x64";
        SetDefaults();
        CleanupStaleTemp();
        AutoLocate();
    }

    private void SetDefaults()
    {
        var install = DefaultInstallRoot();
        var data = DefaultDataRoot();
        var found = ReadRegistryRoots();
        if (found != null)
        {
            install = found.Value.Install;
            if (!string.IsNullOrWhiteSpace(found.Value.Data)) data = found.Value.Data;
        }
        InstallRootBox.Text = install;
        DataRootBox.Text = data;
    }

    private static string DefaultInstallRoot() =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "CLASER", "WeldVision");

    private static string DefaultDataRoot() =>
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "CLASER", "WeldVisionData");

    private string? _autoInstall;
    private string? _autoData;

    // 先按注册表卸载表定位（含迁移/换用户的情况），再逐盘找旧版本目录；
    // 找到的是「已存在的安装目录」时本安装器直接备份旧程序后覆盖安装，等同升级。
    private async void AutoLocate()
    {
        var snapshot = (InstallRootBox.Text.Trim(), DataRootBox.Text.Trim());
        var hit = await Task.Run(DiscoverExisting);
        if (hit == null) return;
        // 用户已经手改过输入框就不覆盖他的选择。
        if (InstallRootBox.Text.Trim() != snapshot.Item1 || DataRootBox.Text.Trim() != snapshot.Item2) return;
        if (!string.Equals(hit.Value.Install, snapshot.Item1, StringComparison.OrdinalIgnoreCase))
        {
            InstallRootBox.Text = hit.Value.Install;
            Log("已定位旧版本程序目录：" + hit.Value.Install);
        }
        if (hit.Value.Data != null && !string.Equals(hit.Value.Data, snapshot.Item2, StringComparison.OrdinalIgnoreCase))
        {
            DataRootBox.Text = hit.Value.Data;
            Log("已定位旧版本数据目录：" + hit.Value.Data);
        }
        Log("将按「覆盖安装」处理：旧程序先备份到数据目录，再放入新版本。");
    }

    private static (string Install, string? Data)? ReadRegistryRoots()
    {
        foreach (var hive in new[] { RegistryHive.CurrentUser, RegistryHive.LocalMachine })
        {
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
            {
                try
                {
                    using var baseKey = RegistryKey.OpenBaseKey(hive, view);
                    using var uninstall = baseKey.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Uninstall");
                    if (uninstall == null) continue;
                    using var self = uninstall.OpenSubKey(ProductKey);
                    if (self != null)
                    {
                        var loc = self.GetValue("InstallLocation") as string;
                        if (!string.IsNullOrWhiteSpace(loc) && Directory.Exists(loc))
                            return (loc!, self.GetValue("DataRoot") as string);
                    }

                    foreach (var name in uninstall.GetSubKeyNames())
                    {
                        using var sub = uninstall.OpenSubKey(name);
                        if (sub == null) continue;
                        var display = sub.GetValue("DisplayName") as string;
                        if (display == null || !display.Contains("焊缝", StringComparison.Ordinal)) continue;
                        var loc = sub.GetValue("InstallLocation") as string;
                        if (string.IsNullOrWhiteSpace(loc) || !Directory.Exists(loc)) continue;
                        return (loc!, sub.GetValue("DataRoot") as string);
                    }
                }
                catch (Exception)
                {
                    // 权限/视图不存在的键直接跳过，换下一个来源。
                }
            }
        }
        return null;
    }

    private static bool LooksLikeInstall(string dir)
    {
        if (string.IsNullOrWhiteSpace(dir) || !Directory.Exists(dir)) return false;
        // 引擎真实入口是 engine\service.py；main.py 只是旧版遗留，两个都认，
        // 否则「逐盘按结构搜索」这条分支永远匹配不上。
        bool engine = File.Exists(Path.Combine(dir, "engine", "service.py"))
                      || File.Exists(Path.Combine(dir, "engine", "main.py"));
        return File.Exists(Path.Combine(dir, "钢管焊缝检测.exe")) && engine;
    }

    private static string? DataFromLayout(string installDir)
    {
        var layout = Path.Combine(installDir, "install-layout.json");
        if (!File.Exists(layout)) return null;
        try
        {
            using var doc = JsonDocument.Parse(File.ReadAllText(layout, Encoding.UTF8));
            var value = doc.RootElement.TryGetProperty("data_root", out var node) ? node.GetString() : null;
            return string.IsNullOrWhiteSpace(value) ? null : value;
        }
        catch (Exception)
        {
            return null;
        }
    }

    private static (string Install, string? Data)? DiscoverExisting()
    {
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var quick = new List<string>
        {
            DefaultInstallRoot(),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), "CLASER", "WeldVision"),
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86), "CLASER", "WeldVision"),
            @"C:\CLASER\WeldVision"
        };
        foreach (var dir in quick)
        {
            if (!LooksLikeInstall(dir) || !seen.Add(dir)) continue;
            return (dir, DataFromLayout(dir));
        }

        // 逐盘搜索：非系统盘优先，限制层数与时间，只认同时含 exe 与 engine\main.py 的目录。
        var system = Path.GetPathRoot(Environment.GetFolderPath(Environment.SpecialFolder.Windows))!;
        var roots = new List<string>();
        foreach (var drive in DriveInfo.GetDrives())
        {
            try
            {
                if (drive.DriveType != DriveType.Fixed || !drive.IsReady) continue;
                if (drive.RootDirectory.FullName.Equals(system, StringComparison.OrdinalIgnoreCase)) continue;
                roots.Add(drive.RootDirectory.FullName);
            }
            catch (IOException)
            {
            }
        }
        roots.Add(system);

        var skip = new[] { "Windows", "$Recycle.Bin", "System Volume Information", "node_modules", "Temp", ".git" };
        var clock = Stopwatch.StartNew();
        foreach (var root in roots)
        {
            var stack = new Stack<(string Path, int Depth)>();
            stack.Push((root, 0));
            while (stack.Count > 0)
            {
                if (clock.Elapsed.TotalSeconds > 25) return null;
                var (current, depth) = stack.Pop();
                if (LooksLikeInstall(current) && seen.Add(current))
                    return (current, DataFromLayout(current));
                if (depth >= 4) continue;
                string[] children;
                try
                {
                    children = Directory.GetDirectories(current);
                }
                catch (Exception)
                {
                    continue;
                }
                foreach (var child in children)
                {
                    var name = Path.GetFileName(child);
                    if (skip.Any(s => string.Equals(s, name, StringComparison.OrdinalIgnoreCase))) continue;
                    stack.Push((child, depth + 1));
                }
            }
        }
        return null;
    }

    private void BrowseInstallRoot(object sender, RoutedEventArgs e)
    {
        var path = PickFolder(InstallRootBox.Text);
        if (!string.IsNullOrWhiteSpace(path)) InstallRootBox.Text = path;
    }

    private void BrowseDataRoot(object sender, RoutedEventArgs e)
    {
        var path = PickFolder(DataRootBox.Text);
        if (!string.IsNullOrWhiteSpace(path)) DataRootBox.Text = path;
    }

    private static string? PickFolder(string initial)
    {
        using var dialog = new Forms.FolderBrowserDialog
        {
            Description = "选择目录",
            SelectedPath = Directory.Exists(initial) ? initial : Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory),
            ShowNewFolderButton = true
        };
        return dialog.ShowDialog() == Forms.DialogResult.OK ? dialog.SelectedPath : null;
    }

    private async void InstallClicked(object sender, RoutedEventArgs e)
    {
        if (_running) return;
        _running = true;
        InstallButton.IsEnabled = false;
        try
        {
            await InstallAsync();
        }
        catch (Exception ex)
        {
            Log("安装失败：" + ex.Message);
            StatusText.Text = "安装失败，程序目录保持原状态";
            StatusText.Foreground = (System.Windows.Media.Brush)FindResource("DangerRed");
            MessageBox.Show(this, ex.Message, "钢管焊缝检测安装", MessageBoxButton.OK, MessageBoxImage.Error);
        }
        finally
        {
            _running = false;
            InstallButton.IsEnabled = true;
            TryDeleteTemp();
        }
    }

    private async Task InstallAsync()
    {
        var installRoot = Path.GetFullPath(InstallRootBox.Text.Trim());
        var dataRoot = Path.GetFullPath(DataRootBox.Text.Trim());
        ValidateRoots(installRoot, dataRoot);
        Directory.CreateDirectory(dataRoot);
        Log($"准备安装完整程序 {TargetVersion}。");
        CheckSystem();
        SetProgress(5, "正在读取完整载荷…");

        Directory.CreateDirectory(_tempRoot);
        var zipPath = Path.Combine(_tempRoot, "payload.zip");
        await CopyPayloadToDisk(zipPath);
        SetProgress(12, "正在检查安装载荷…");

        using var archive = ZipFile.OpenRead(zipPath);
        var manifest = ReadManifest(archive);
        if (!string.Equals(manifest.Version, TargetVersion, StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException($"载荷版本为 {manifest.Version}，不是目标版本 {TargetVersion}。");
        ValidateArchivePaths(archive);
        Log($"载荷校验通过，共 {manifest.Files.Count} 个文件，未压缩约 {manifest.UncompressedBytes:N0} 字节。");

        var oldRoot = Directory.Exists(installRoot) ? installRoot : null;
        EnsureProductStopped(oldRoot);
        var stamp = DateTime.Now.ToString("yyyyMMdd-HHmmss");
        var backupRoot = Path.Combine(dataRoot, "升级备份", stamp, "程序");
        var stageRoot = Path.Combine(_tempRoot, "payload");
        SetProgress(18, "正在解压到临时目录…");
        ExtractArchive(archive, stageRoot);
        ValidateExtractedTree(stageRoot, manifest);

        SetProgress(62, "正在备份旧程序并切换目录…");
        if (oldRoot != null)
        {
            Directory.CreateDirectory(Path.GetDirectoryName(backupRoot)!);
            await MoveDirAsync(installRoot, backupRoot, "备份旧程序");
            Log("旧程序已备份到：" + backupRoot);
        }

        try
        {
            await MoveDirAsync(stageRoot, installRoot, "布置程序文件");
            WriteInstallLayout(installRoot, dataRoot);
            EnsureDataConfig(installRoot, dataRoot, oldRoot != null ? Path.GetDirectoryName(backupRoot)! : null);
            WriteRegistry(installRoot, dataRoot);
            CreateShortcuts(installRoot);
            SetProgress(82, "正在执行离线预检…");
            await RunPreflight(installRoot, dataRoot);
            if (InstallGigEBox.IsChecked == true)
                await InstallGigEDriver(installRoot);
            SetProgress(100, "安装完成");
            StatusText.Text = $"已安装 / 升级到 {TargetVersion}";
            StatusText.Foreground = (System.Windows.Media.Brush)FindResource("OkGreen");
            Log("安装完成。配置、原图、结果和日志目录已保留。");
        }
        catch
        {
            if (Directory.Exists(installRoot)) Directory.Delete(installRoot, true);
            if (oldRoot != null && Directory.Exists(backupRoot))
                await MoveDirAsync(backupRoot, installRoot, "回滚旧程序");
            RestoreConfigBackup(dataRoot, backupRoot);
            throw;
        }
    }

    private static bool SameVolume(string a, string b) =>
        string.Equals(Path.GetPathRoot(Path.GetFullPath(a)) ?? string.Empty,
                      Path.GetPathRoot(Path.GetFullPath(b)) ?? string.Empty,
                      StringComparison.OrdinalIgnoreCase);

    // Directory.Move 只能在同一个卷内完成。程序目录默认在 C 盘、升级备份在数据目录
    // （可能位于 D 盘），跨卷调用会直接抛 "Move will not work across volumes"。
    // 这里跨卷时改为「复制到 .moving 临时名 → 同卷改名 → 删源」，
    // 中途失败不会在目标位置留下半成品目录。
    private async Task MoveDirAsync(string source, string target, string label)
    {
        if (!Directory.Exists(source)) return;
        Directory.CreateDirectory(Path.GetDirectoryName(target)!);
        if (SameVolume(source, target))
        {
            if (Directory.Exists(target)) Directory.Delete(target, true);
            Directory.Move(source, target);
            return;
        }

        Log($"{label}：跨卷搬移，改为复制后删除源目录。");
        var staging = target + ".moving";
        if (Directory.Exists(staging)) Directory.Delete(staging, true);
        await CopyTreeAsync(source, staging, label);
        if (Directory.Exists(target)) Directory.Delete(target, true);
        Directory.Move(staging, target);
        await Task.Run(() => Directory.Delete(source, true));
    }

    private async Task CopyTreeAsync(string source, string target, string label)
    {
        await Task.Run(() =>
        {
            Directory.CreateDirectory(target);
            var files = Directory.GetFiles(source, "*", SearchOption.AllDirectories);
            long total = 0;
            foreach (var file in files) total += new FileInfo(file).Length;
            long done = 0;
            var next = 10;
            foreach (var file in files)
            {
                var dest = Path.Combine(target, Path.GetRelativePath(source, file));
                Directory.CreateDirectory(Path.GetDirectoryName(dest)!);
                File.Copy(file, dest, true);
                done += new FileInfo(file).Length;
                if (total <= 0) continue;
                var pct = (int)(done * 100 / total);
                if (pct < next) continue;
                next = pct - pct % 10 + 10;
                Log($"{label} {Math.Min(pct, 100)}%");
            }
        });
    }

    private void TryDeleteTemp()
    {
        try
        {
            if (Directory.Exists(_tempRoot)) Directory.Delete(_tempRoot, true);
        }
        catch (IOException)
        {
            // 载荷文件仍被占用时留给下次启动清理，不影响安装结果。
        }
        catch (UnauthorizedAccessException)
        {
        }
    }

    private void CleanupStaleTemp()
    {
        // 装载 200 MB+ 载荷，异常退出会在 %TEMP% 留下上 G 的残留，启动时清掉上次的。
        try
        {
            foreach (var dir in Directory.GetDirectories(Path.GetTempPath(), "CLASER-WeldVision-Installer-*"))
            {
                if (string.Equals(dir, _tempRoot, StringComparison.OrdinalIgnoreCase)) continue;
                try
                {
                    Directory.Delete(dir, true);
                }
                catch (IOException)
                {
                }
                catch (UnauthorizedAccessException)
                {
                }
            }
        }
        catch (IOException)
        {
        }
    }

    private static void ValidateRoots(string installRoot, string dataRoot)
    {
        if (string.IsNullOrWhiteSpace(installRoot) || string.IsNullOrWhiteSpace(dataRoot))
            throw new ArgumentException("程序目录和数据目录不能为空。");
        if (string.Equals(installRoot, dataRoot, StringComparison.OrdinalIgnoreCase)
            || installRoot.StartsWith(dataRoot + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)
            || dataRoot.StartsWith(installRoot + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new ArgumentException("程序目录和数据目录不能相同或相互包含。");
    }

    private static void CheckSystem()
    {
        if (!OperatingSystem.IsWindows() || !Environment.Is64BitOperatingSystem)
            throw new PlatformNotSupportedException("此安装包只支持 Windows 64 位系统。");
        if (Environment.OSVersion.Version.Major < 10)
            throw new PlatformNotSupportedException("此安装包需要 Windows 10 或 Windows 11。");
    }

    private async Task CopyPayloadToDisk(string zipPath)
    {
        var asm = Assembly.GetExecutingAssembly();
        await using var input = asm.GetManifestResourceStream("WeldVisionInstaller.payload.zip")
            ?? throw new InvalidDataException("安装器缺少完整载荷。");
        await using var output = File.Create(zipPath);
        await input.CopyToAsync(output);
    }

    private sealed record Manifest(string Version, List<ManifestFile> Files, long UncompressedBytes);
    private sealed record ManifestFile(string Path, string Sha256, long Bytes);

    private static Manifest ReadManifest(ZipArchive archive)
    {
        var entry = archive.GetEntry("manifest.json") ?? throw new InvalidDataException("载荷缺少 manifest.json。");
        using var reader = new StreamReader(entry.Open(), Encoding.UTF8, true);
        using var json = JsonDocument.Parse(reader.ReadToEnd());
        var root = json.RootElement;
        var files = root.GetProperty("files").EnumerateArray().Select(x =>
            new ManifestFile(x.GetProperty("path").GetString()!, x.GetProperty("sha256").GetString()!, x.GetProperty("bytes").GetInt64())).ToList();
        return new Manifest(root.GetProperty("version").GetString()!, files, root.GetProperty("uncompressed_bytes").GetInt64());
    }

    private static void ValidateArchivePaths(ZipArchive archive)
    {
        foreach (var entry in archive.Entries)
        {
            var path = entry.FullName.Replace('\\', '/');
            if (path.StartsWith('/') || path.Contains("../", StringComparison.Ordinal) || Path.IsPathRooted(path))
                throw new InvalidDataException("载荷包含不安全路径：" + entry.FullName);
        }
    }

    private static void ExtractArchive(ZipArchive archive, string stageRoot)
    {
        Directory.CreateDirectory(stageRoot);
        foreach (var entry in archive.Entries)
        {
            var target = Path.GetFullPath(Path.Combine(stageRoot, entry.FullName.Replace('/', Path.DirectorySeparatorChar)));
            if (!target.StartsWith(Path.GetFullPath(stageRoot) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("载荷路径越界：" + entry.FullName);
            if (string.IsNullOrEmpty(entry.Name))
            {
                Directory.CreateDirectory(target);
                continue;
            }
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            using var input = entry.Open();
            using var output = File.Create(target);
            input.CopyTo(output);
        }
    }

    private static void ValidateExtractedTree(string root, Manifest manifest)
    {
        foreach (var item in manifest.Files)
        {
            var path = Path.Combine(root, item.Path.Replace('/', Path.DirectorySeparatorChar));
            if (!File.Exists(path) || new FileInfo(path).Length != item.Bytes)
                throw new InvalidDataException("文件缺失或大小不符：" + item.Path);
            using var stream = File.OpenRead(path);
            var hash = Convert.ToHexString(SHA256.HashData(stream));
            if (!string.Equals(hash, item.Sha256, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("文件校验不符：" + item.Path);
        }
    }

    private static void EnsureProductStopped(string? installRoot)
    {
        if (installRoot == null) return;
        var exe = Path.Combine(installRoot, "钢管焊缝检测.exe");
        foreach (var process in Process.GetProcessesByName("钢管焊缝检测"))
        {
            try
            {
                if (string.Equals(process.MainModule?.FileName, exe, StringComparison.OrdinalIgnoreCase))
                {
                    process.CloseMainWindow();
                    if (!process.WaitForExit(5000))
                        throw new InvalidOperationException("检测软件仍在运行，请先关闭后再安装。");
                }
            }
            catch (System.ComponentModel.Win32Exception)
            {
                throw new InvalidOperationException("无法确认检测软件状态，请先手动关闭后再安装。");
            }
        }
    }

    private static void WriteInstallLayout(string installRoot, string dataRoot)
    {
        var layout = new
        {
            product = ProductKey,
            version = TargetVersion,
            install_root = installRoot,
            data_root = dataRoot,
            installed_at = DateTimeOffset.Now.ToString("O")
        };
        File.WriteAllText(Path.Combine(installRoot, "install-layout.json"),
            JsonSerializer.Serialize(layout, new JsonSerializerOptions { WriteIndented = true }), new UTF8Encoding(false));
    }

    private static void EnsureDataConfig(string installRoot, string dataRoot, string? upgradeBackupDir)
    {
        var configDir = Path.Combine(dataRoot, "config");
        Directory.CreateDirectory(configDir);
        var config = Path.Combine(configDir, "config.json");
        var defaultConfig = Path.Combine(installRoot, "defaults", "config.json");
        if (!File.Exists(config))
        {
            File.Copy(defaultConfig, config);
        }
        else
        {
            if (!string.IsNullOrWhiteSpace(upgradeBackupDir))
            {
                var backup = Path.Combine(upgradeBackupDir, "配置", "config.json");
                Directory.CreateDirectory(Path.GetDirectoryName(backup)!);
                File.Copy(config, backup, true);
            }

            var existing = ParseConfigObject(config);
            var defaults = ParseConfigObject(defaultConfig);
            MergeMissingConfig(defaults, existing);
            var json = existing.ToJsonString(new JsonSerializerOptions { WriteIndented = true });
            File.WriteAllText(config, json + Environment.NewLine, new UTF8Encoding(false));
        }
        Directory.CreateDirectory(Path.Combine(dataRoot, "logs"));
        Directory.CreateDirectory(Path.Combine(dataRoot, "钢管焊缝运行数据"));
    }

    private static JsonObject ParseConfigObject(string path)
    {
        var node = JsonNode.Parse(File.ReadAllText(path, Encoding.UTF8));
        return node as JsonObject
            ?? throw new InvalidDataException("配置文件根节点必须是 JSON 对象：" + path);
    }

    private static void MergeMissingConfig(JsonObject defaults, JsonObject existing)
    {
        foreach (var item in defaults)
        {
            if (!existing.TryGetPropertyValue(item.Key, out var current) || current is null)
            {
                existing[item.Key] = item.Value?.DeepClone();
                continue;
            }

            if (item.Value is JsonObject defaultObject && current is JsonObject existingObject)
                MergeMissingConfig(defaultObject, existingObject);
        }
    }

    private static void RestoreConfigBackup(string dataRoot, string backupRoot)
    {
        var backup = Path.Combine(Path.GetDirectoryName(backupRoot)!, "配置", "config.json");
        if (!File.Exists(backup)) return;
        var configDir = Path.Combine(dataRoot, "config");
        Directory.CreateDirectory(configDir);
        File.Copy(backup, Path.Combine(configDir, "config.json"), true);
    }

    private static void WriteRegistry(string installRoot, string dataRoot)
    {
        using var key = Registry.CurrentUser.CreateSubKey($@"Software\Microsoft\Windows\CurrentVersion\Uninstall\{ProductKey}");
        key!.SetValue("DisplayName", "CLASER · 钢管内壁焊缝检测");
        key.SetValue("DisplayVersion", TargetVersion);
        key.SetValue("InstallLocation", installRoot);
        key.SetValue("DataRoot", dataRoot);
        key.SetValue("Publisher", "CLASER");
        key.SetValue("UninstallString", $"powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"{Path.Combine(installRoot, "uninstall.ps1")}\"");
    }

    private static void CreateShortcuts(string installRoot)
    {
        var exe = Path.Combine(installRoot, "钢管焊缝检测.exe");
        var desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        var start = Environment.GetFolderPath(Environment.SpecialFolder.StartMenu);
        var folder = Path.Combine(start, "程序", "CLASER");
        Directory.CreateDirectory(folder);
        CreateShortcut(Path.Combine(desktop, "钢管内壁焊缝检测.lnk"), exe, installRoot);
        CreateShortcut(Path.Combine(folder, "钢管内壁焊缝检测.lnk"), exe, installRoot);
    }

    private static void CreateShortcut(string link, string target, string workingDirectory)
    {
        var shellType = Type.GetTypeFromProgID("WScript.Shell");
        if (shellType == null) return;
        dynamic shell = Activator.CreateInstance(shellType)!;
        dynamic shortcut = shell.CreateShortcut(link);
        shortcut.TargetPath = target;
        shortcut.WorkingDirectory = workingDirectory;
        shortcut.Description = "钢管内壁焊缝检测";
        shortcut.Save();
    }

    private async Task RunPreflight(string installRoot, string dataRoot)
    {
        var python = Path.Combine(installRoot, "python", "python.exe");
        var script = Path.Combine(installRoot, "engine", "preflight.py");
        var outputDir = Path.Combine(dataRoot, "logs", "preflight-" + DateTime.Now.ToString("yyyyMMdd-HHmmss"));
        Directory.CreateDirectory(outputDir);
        var output = Path.Combine(outputDir, "preflight.txt");
        var psi = new ProcessStartInfo(python, $"\"{script}\" --output \"{outputDir}\"")
        {
            WorkingDirectory = installRoot,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        Process? process;
        try
        {
            process = Process.Start(psi);
        }
        catch (Win32Exception ex)
        {
            var message = string.Join(Environment.NewLine,
                "无法启动内置 Python 离线预检。",
                $"系统错误码：{ex.NativeErrorCode}",
                $"系统信息：{ex.Message}",
                $"系统版本：{Environment.OSVersion.Version}",
                "请确认目标计算机为受支持的 Windows 10/11 x64 版本，并安装系统更新后重试。");
            File.WriteAllText(output, message + Environment.NewLine, new UTF8Encoding(false));
            Log(message);
            throw new InvalidOperationException("内置 Python 无法启动，详细信息已写入：" + output, ex);
        }

        if (process == null)
        {
            var message = "无法启动内置 Python 离线预检，详细信息已写入：" + output;
            File.WriteAllText(output, message + Environment.NewLine, new UTF8Encoding(false));
            Log(message);
            throw new InvalidOperationException(message);
        }

        using (process)
        {
            var stdout = await process.StandardOutput.ReadToEndAsync();
            var stderr = await process.StandardError.ReadToEndAsync();
            await process.WaitForExitAsync();
            File.WriteAllText(output, stdout + Environment.NewLine + stderr, new UTF8Encoding(false));
            Log(stdout.Trim());
            if (process.ExitCode != 0) throw new InvalidOperationException("离线预检失败，日志：" + output);
        }
    }

    private async Task InstallGigEDriver(string installRoot)
    {
        var driver = Path.Combine(installRoot, "vendor", "MVS", "Drivers", "GigE", "GigEInst.exe");
        if (!File.Exists(driver))
        {
            Log("未找到 GigE 驱动安装程序，跳过。");
            return;
        }
        Log("启动 GigE 驱动安装程序，请在系统权限提示中确认。");
        using var process = Process.Start(new ProcessStartInfo(driver) { UseShellExecute = true, Verb = "runas" });
        if (process != null) await process.WaitForExitAsync();
        Log("GigE 驱动安装程序已退出，退出码：" + (process?.ExitCode.ToString() ?? "未知"));
    }

    private void Log(string text)
    {
        Dispatcher.Invoke(() =>
        {
            LogBox.AppendText($"[{DateTime.Now:HH:mm:ss}] {text}{Environment.NewLine}");
            LogBox.ScrollToEnd();
        });
    }

    private void SetProgress(double value, string message)
    {
        Dispatcher.Invoke(() =>
        {
            Progress.Value = value;
            StatusText.Text = message;
            StatusText.Foreground = (System.Windows.Media.Brush)FindResource("TextSecondary");
        });
        Log(message);
    }
}
