using System;
using System.IO;
using System.Text;
using System.Windows;
using System.Windows.Threading;

namespace WeldVision;

public partial class App : Application
{
    protected override void OnStartup(StartupEventArgs e)
    {
        AppDomain.CurrentDomain.UnhandledException += delegate(object s, UnhandledExceptionEventArgs args)
        {
            Log("AppDomain", args.ExceptionObject as Exception);
        };
        DispatcherUnhandledException += delegate(object s, DispatcherUnhandledExceptionEventArgs args)
        {
            Log("Dispatcher", args.Exception);
        };
        System.Threading.Tasks.TaskScheduler.UnobservedTaskException += delegate(object s, System.Threading.Tasks.UnobservedTaskExceptionEventArgs args)
        {
            Log("Task", args.Exception);
        };
        base.OnStartup(e);
        // 不用 StartupUri：手动建窗口才能把 XAML 解析异常抓在本进程里落盘。
        try
        {
            MainWindow window = new MainWindow();
            MainWindow = window;
            window.Show();
        }
        catch (Exception ex)
        {
            Log("MainWindow", ex);
            // 不弹模态框：夜间无人值守时弹窗会一直挂在屏幕上，挡住后续自动流程。
            // 改为写事件日志 + %TEMP%\wv_crash\crash.log，两者都不需要人点确定。
            ReportToEventLog(ex);
            Shutdown(1);
        }
    }

    /// <summary>写 Windows 事件日志，替代原来的「启动失败」弹窗；无权限时静默跳过。</summary>
    private static void ReportToEventLog(Exception ex)
    {
        try
        {
            System.Diagnostics.EventLog.WriteEntry(
                "Application",
                "钢管焊缝检测启动失败（已写 %TEMP%\\wv_crash\\crash.log）：" + ex,
                System.Diagnostics.EventLogEntryType.Error);
        }
        catch
        {
        }
    }

    /// <summary>启动阶段崩溃时界面还没出来，只能落盘；路径固定为 %TEMP%\wv_crash\crash.log。</summary>
    private static void Log(string source, Exception ex)
    {
        try
        {
            string dir = Path.Combine(Path.GetTempPath(), "wv_crash");
            Directory.CreateDirectory(dir);
            StringBuilder sb = new StringBuilder();
            sb.AppendLine("[" + DateTime.Now.ToString("O") + "] " + source + "  版本 " + typeof(App).Assembly.GetName().Version);
            sb.AppendLine(ex == null ? "(no exception object)" : ex.ToString());
            sb.AppendLine(new string('-', 70));
            File.AppendAllText(Path.Combine(dir, "crash.log"), sb.ToString(), new UTF8Encoding(false));
        }
        catch
        {
        }
    }
}
