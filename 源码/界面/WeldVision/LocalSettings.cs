using System;
using System.Diagnostics;
using Microsoft.Win32;

namespace WeldVision
{
	/// <summary>
	/// 当前用户级设置：开机自启动与窗口最大化。
	/// 存注册表而不是 config.json，因为这两项属于"这台工控机的行为"，
	/// 不随运行数据目录迁移；也不需要管理员权限。
	/// </summary>
	internal static class LocalSettings
	{
		private const string RunKey = "Software\\Microsoft\\Windows\\CurrentVersion\\Run";
		private const string AppKey = "Software\\CLASER\\WeldVision";
		private const string RunName = "CLASER.WeldVision";
		private const string MaximizedName = "StartMaximized";

		public static string Executable
		{
			get
			{
				try
				{
					return Process.GetCurrentProcess().MainModule?.FileName ?? "";
				}
				catch (Exception)
				{
					return "";
				}
			}
		}

		/// <summary>启动项是否指向当前这个 EXE；指向别处（换过安装目录）视为未启用。</summary>
		public static bool AutoStart
		{
			get
			{
				try
				{
					using (RegistryKey key = Registry.CurrentUser.OpenSubKey(RunKey))
					{
						string value = key?.GetValue(RunName) as string;
						return !string.IsNullOrEmpty(value) && value.Trim('"').Equals(Executable, StringComparison.OrdinalIgnoreCase);
					}
				}
				catch (Exception)
				{
					return false;
				}
			}
			set
			{
				using (RegistryKey key = Registry.CurrentUser.CreateSubKey(RunKey))
				{
					if (value)
					{
						key.SetValue(RunName, "\"" + Executable + "\"");
					}
					else
					{
						key.DeleteValue(RunName, false);
					}
				}
			}
		}

		/// <summary>缺省开启，保持 1.1.4 及以前"启动即最大化"的现场习惯。</summary>
		public static bool StartMaximized
		{
			get
			{
				try
				{
					using (RegistryKey key = Registry.CurrentUser.OpenSubKey(AppKey))
					{
						object value = key?.GetValue(MaximizedName);
						return value == null || Convert.ToInt32(value) != 0;
					}
				}
				catch (Exception)
				{
					return true;
				}
			}
			set
			{
				using (RegistryKey key = Registry.CurrentUser.CreateSubKey(AppKey))
				{
					key.SetValue(MaximizedName, value ? 1 : 0, RegistryValueKind.DWord);
				}
			}
		}
	}
}
