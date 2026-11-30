using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;

namespace WeldVision;

public sealed class EngineClient
{
	private Process? process;

	private bool stopping;

	private readonly object logLock = new object();

	public string Root { get; } = AppContext.BaseDirectory;

	public string ConfigPath
	{
		get
		{
			string path = Path.Combine(Root, "install-layout.json");
			if (!File.Exists(path))
			{
				return Path.Combine(Root, "config.json");
			}
			using JsonDocument jsonDocument = JsonDocument.Parse(File.ReadAllText(path));
			JsonElement rootElement = jsonDocument.RootElement;
			if (rootElement.GetProperty("product").GetString() != "CLASER.WeldVision")
			{
				throw new InvalidDataException("安装目录标记无效，请修复安装。");
			}
			return Path.Combine(rootElement.GetProperty("data_root").GetString(), "config", "config.json");
		}
	}

	public event Action<JsonElement>? Event;

	public event Action<string>? Error;

	public void Start()
	{
		stopping = false;
		string text = Path.Combine(Root, "python", "python.exe");
		string text2 = Path.Combine(Root, "engine", "service.py");
		if (!File.Exists(text) || !File.Exists(text2))
		{
			throw new FileNotFoundException("软件包缺少运行时或算法，请保留完整发布文件夹。");
		}
		ProcessStartInfo processStartInfo = new ProcessStartInfo(text)
		{
			WorkingDirectory = Path.GetDirectoryName(ConfigPath),
			UseShellExecute = false,
			CreateNoWindow = true,
			RedirectStandardInput = true,
			RedirectStandardOutput = true,
			RedirectStandardError = true,
			StandardInputEncoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false),
			StandardOutputEncoding = Encoding.UTF8,
			StandardErrorEncoding = Encoding.UTF8
		};
		processStartInfo.ArgumentList.Add("-I");
		processStartInfo.ArgumentList.Add("-B");
		processStartInfo.ArgumentList.Add("-u");
		processStartInfo.ArgumentList.Add(text2);
		process = new Process
		{
			StartInfo = processStartInfo,
			EnableRaisingEvents = true
		};
		process.OutputDataReceived += delegate(object _, DataReceivedEventArgs args)
		{
			if (args.Data == null)
			{
				return;
			}
			try
			{
				using JsonDocument jsonDocument = JsonDocument.Parse(args.Data);
				this.Event?.Invoke(jsonDocument.RootElement.Clone());
			}
			catch (Exception ex)
			{
				Report("读取服务消息失败：" + ex.Message);
			}
		};
		process.ErrorDataReceived += delegate(object _, DataReceivedEventArgs args)
		{
			if (args.Data != null)
			{
				Report(args.Data);
			}
		};
		process.Exited += delegate
		{
			if (!stopping)
			{
				Report("算法服务已退出，请查看数据目录logs中的启动记录。");
			}
		};
		process.Start();
		process.BeginOutputReadLine();
		process.BeginErrorReadLine();
	}

	public async Task Send(object command)
	{
		if (process == null || process.HasExited)
		{
			throw new InvalidOperationException("算法服务未运行");
		}
		await process.StandardInput.WriteLineAsync(JsonSerializer.Serialize(command));
		await process.StandardInput.FlushAsync();
	}

	public async Task Stop()
	{
		if (process != null && !process.HasExited)
		{
			stopping = true;
			await Send(new
			{
				command = "quit"
			});
			await process.WaitForExitAsync();
			process.Dispose();
			process = null;
		}
	}

	private void Report(string message)
	{
		try
		{
			string text = Path.GetDirectoryName(ConfigPath);
			if (File.Exists(Path.Combine(Root, "install-layout.json")))
			{
				text = Directory.GetParent(text).FullName;
			}
			string text2 = Path.Combine(text, "logs");
			Directory.CreateDirectory(text2);
			lock (logLock)
			{
				File.AppendAllText(Path.Combine(text2, "startup-errors.log"), DateTime.Now.ToString("O") + " " + message + Environment.NewLine, new UTF8Encoding(encoderShouldEmitUTF8Identifier: false));
			}
		}
		catch
		{
		}
		this.Error?.Invoke(message);
	}
}
