using System;
using System.CodeDom.Compiler;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Threading;
using Microsoft.Win32;

namespace WeldVision;

public partial class MainWindow : Window
{
	private readonly EngineClient engine = new EngineClient();

	private JsonObject config = new JsonObject();

	private string dataDir = "";

	private string currentId = "";

	private bool closing;

	private bool canClose;

	private bool connected;

	private bool busy;

	private bool savingSettings;

	private bool reconnectingAfterSave;

	private bool savingImages;

	private bool savingStorage;

	private bool savingMaintenance;

	private bool savingSeamJudge;

	private bool startupReady;

	private int archiveSequence;

	private string appliedTrigger = "";

	private bool liveActive;

	private bool ioActive;

	// 主界面出图默认给「原图」：现场反馈要先看清这一帧到底拍到了什么，
	// 再决定要不要看叠加了绿色检出线的结果图。两张图都留在内存里，点按钮切换。
	private BitmapImage previewSourceImage;

	private BitmapImage previewResultImage;

	private bool previewShowSource = true;

	private bool ioResumed;

	private readonly bool resumeIo = Environment.GetCommandLineArgs().Contains("--wait-line0");

	private Mutex? singleton;

	private readonly bool testLive = Environment.GetCommandLineArgs().Contains("--test-live");

	private readonly bool testLayout = Environment.GetCommandLineArgs().Contains("--test-layout");

	private readonly bool testPicker = Environment.GetCommandLineArgs().Contains("--test-picker");

	private readonly bool testControls = Environment.GetCommandLineArgs().Contains("--test-controls");

	private readonly bool testImageSaving = Environment.GetCommandLineArgs().Contains("--test-save-images");

	private readonly bool testStartup = Environment.GetCommandLineArgs().Contains("--test-startup");

	private readonly string? testResult = Argument("--test-result");

	private readonly List<JsonElement> testEvents = new List<JsonElement>();

	private readonly List<object> centeringRows = new List<object>();

	private bool testStarted;








































































































	private string SelectedTriggerSource => (TriggerSource.SelectedValue as string) ?? throw new InvalidOperationException("请选择触发源");

	private static string? Argument(string name)
	{
		string[] commandLineArgs = Environment.GetCommandLineArgs();
		int num = Array.IndexOf(commandLineArgs, name);
		if (num < 0 || num + 1 >= commandLineArgs.Length)
		{
			return null;
		}
		return commandLineArgs[num + 1];
	}

	public MainWindow()
	{
		InitializeComponent();
		// 版本一律取程序集，不写死 —— 写死过两次（安装器和这里），每次升版本都忘。
		VersionBadge.Text = "WELD VISION  /  V" + AppVersion();
		if (File.Exists(Path.Combine(engine.Root, "assets", "fonts", "NotoSansCJKsc-Regular.otf")))
		{
			base.FontFamily = new FontFamily(new Uri(engine.Root), "Microsoft YaHei UI, ./assets/fonts/#Noto Sans CJK SC");
			Timing.FontFamily = new FontFamily(new Uri(engine.Root), "Consolas, Microsoft YaHei UI, ./assets/fonts/#Noto Sans CJK SC");
		}
		base.Width = Math.Min(base.Width, SystemParameters.WorkArea.Width);
		base.Height = Math.Min(base.Height, SystemParameters.WorkArea.Height);
		if (!testLayout && !testControls && !testImageSaving && !testLive && !testStartup && testResult == null && LocalSettings.StartMaximized)
		{
			base.WindowState = WindowState.Maximized;
		}
		singleton = new Mutex(initiallyOwned: true, (testLayout || testControls || testImageSaving || testPicker || testStartup || testResult != null) ? $"Local\\SteelWeldVision.LayoutTest.{Environment.ProcessId}" : "Local\\SteelWeldVision", out var createdNew);
		if (!createdNew)
		{
			// 无人值守（夜间跑批/计划任务）不允许弹模态框：弹了会一直挂在屏幕上，
			// 挡住夜间自动流程。重复启动直接静默退出，主实例的窗口本来就开着。
			Application.Current.Shutdown();
			return;
		}
		engine.Event += delegate(JsonElement e)
		{
			base.Dispatcher.BeginInvoke((Action)delegate
			{
				HandleEvent(e);
			});
		};
		engine.Error += delegate(string e)
		{
			base.Dispatcher.BeginInvoke((Action)delegate
			{
				SetBrakeState(null);
				if (savingSettings)
				{
					SetSaveStatus("保存失败：" + e, Brushes.OrangeRed, inProgress: false);
				}
				if (savingImages)
				{
					ImageSavingFailed(e);
				}
				if (savingStorage)
				{
					StorageFailed(e);
				}
				if (savingMaintenance)
				{
					savingMaintenance = false;
					MaintenanceStatus.Text = "保存失败：" + e;
					MaintenanceStatus.Foreground = Brushes.OrangeRed;
				}
				AddLog(e);
			});
		};
	}

	private void ShowAlarm(string title, string detail, string hint, bool blocking)
	{
		// 顶部通栏报警：以前只在「触发与停车」页底部一行小字，人在生产监控页根本看不到。
		AlarmTitle.Text = title;
		AlarmDetail.Text = detail;
		AlarmHint.Text = hint;
		AlarmBanner.Background = new SolidColorBrush(blocking
			? Color.FromRgb(0x4A, 0x11, 0x13) : Color.FromRgb(0x3A, 0x2E, 0x10));
		AlarmBanner.BorderBrush = new SolidColorBrush(blocking
			? Color.FromRgb(0xE5, 0x48, 0x4D) : Color.FromRgb(0xE0, 0xA0, 0x30));
		AlarmTitle.Foreground = new SolidColorBrush(blocking
			? Color.FromRgb(0xFF, 0x8F, 0x8F) : Color.FromRgb(0xF0, 0xC9, 0x78));
		AlarmBanner.Visibility = Visibility.Visible;
	}

	private void ClearAlarm()
	{
		AlarmBanner.Visibility = Visibility.Collapsed;
	}

	private static BitmapImage DecodeJpeg(string base64)
	{
		if (string.IsNullOrEmpty(base64))
		{
			return null;
		}
		using MemoryStream stream = new MemoryStream(Convert.FromBase64String(base64));
		BitmapImage bitmap = new BitmapImage();
		bitmap.BeginInit();
		bitmap.CacheOption = BitmapCacheOption.OnLoad;
		bitmap.StreamSource = stream;
		bitmap.EndInit();
		bitmap.Freeze();
		return bitmap;
	}

	private void ShowPreviewImages(BitmapImage source, BitmapImage result, bool dark = false,
		bool preferSource = false)
	{
		// 原图与结果图分开存：切换只看显示，不重新向服务端要图。
		// preferSource 由事件类型决定：定位成功→先给结果图（带绿线）；
		// 链路失败→先给原图（先看清这一帧到底拍到了什么）。
		previewSourceImage = source;
		previewResultImage = result;
		previewFrameDark = dark;
		previewShowSource = preferSource;
		ApplyPreviewMode();
	}

	private bool previewFrameDark;

	private void ApplyPreviewMode()
	{
		if (previewSourceImage == null && previewResultImage == null)
		{
			return;
		}
		// 只有两张都在时才能切换；老版本服务端不发 source_image，此时只显示结果图，
		// 按钮置灰而不是假装能切（否则点一下会变成空白）。
		bool canToggle = previewSourceImage != null && previewResultImage != null;
		bool showSource = previewShowSource && previewSourceImage != null;
		Preview.Source = showSource ? previewSourceImage : previewResultImage;
		Placeholder.Visibility = Visibility.Collapsed;
		ImageModeButton.IsEnabled = canToggle;
		ImageModeButton.Content = canToggle
			? (showSource ? "看结果图" : "看原图")
			: (showSource ? "原图" : "结果图");
		ImageModeButton.ToolTip = canToggle
			? (showSource ? "当前显示相机原图；点这里看带检出方向的结果图"
			              : "当前显示结果图；点这里看相机原图")
			: "这一帧只有一张图（服务端没发原图），无法切换";
		string hint = canToggle
			? (showSource ? "｜点右上「看结果图」查看检出方向" : "｜点右上「看原图」切回原图")
			: "";
		if (showSource)
		{
			PreviewNote.Text = previewFrameDark
				? "相机原图（这一帧几乎全黑，原图就是黑的）" + hint
				: "相机原图，未叠加任何线条" + hint + "\n角度基准：上方 0°，顺时针；正下方 180°";
		}
		else
		{
			PreviewNote.Text = previewFrameDark
				? "失败说明 + 同图拉伸缩略" + hint
				: "绿色：检出焊缝方向（仅一条直线）" + hint + "\n角度基准：上方 0°，顺时针；正下方 180°";
		}
	}

	private void ToggleImageMode(object sender, RoutedEventArgs e)
	{
		previewShowSource = !previewShowSource;
		ApplyPreviewMode();
	}

	private void AddLog(string text)
	{
		if (Log.Text.Length > 24000)
		{
			TextBox log = Log;
			string text2 = Log.Text;
			int length = text2.Length;
			int num = length - 16000;
			log.Text = text2.Substring(num, length - num);
		}
		Log.AppendText($"{DateTime.Now:HH:mm:ss.fff}  {text}\n");
		Log.ScrollToEnd();
		base.Dispatcher.BeginInvoke((Action)delegate
		{
			Log.ScrollToEnd();
		}, DispatcherPriority.Loaded);
	}

	private async void OnLoaded(object sender, RoutedEventArgs args)
	{
		if (testPicker)
		{
			Pages.SelectedIndex = 4;
			EnumerateStatus.Text = "自检：模拟枚举到三台相机";
			CameraPicker.Show(this, new List<CameraDevice>
			{
				// 自检用的示例设备，不是现场配置；真实序列号与 IP 不进入仓库。
				new CameraDevice { Model = "MV-CS200-10GC", Serial = "DB0000001", Ip = "192.168.1.101", Mac = "00-11-22-33-44-01" },
				new CameraDevice { Model = "MV-CS200-10GC", Serial = "DB0000002", Ip = "192.168.1.102", Mac = "00-11-22-33-44-02" },
				new CameraDevice { Model = "MV-CU120-10GM", Serial = "DA0000003", Ip = "192.168.1.103", Mac = "00-11-22-33-44-03" },
			});
			return;
		}
		if (testLayout)
		{
			await VerifyLayout();
			return;
		}
		if (testStartup)
		{
			VerifyStartupSettings();
			return;
		}
		if (testControls)
		{
			await VerifyControlStates();
			return;
		}
		if (testImageSaving)
		{
			await VerifyImageSaving();
			return;
		}
		if (testResult != null)
		{
			await VerifyResult();
			return;
		}
		try
		{
			engine.Start();
		}
		catch (Exception ex)
		{
			AddLog(ex.Message);
			State.Text = "启动失败";
		}
		if (testLive)
		{
			await Task.Delay(60000);
			if (!canClose)
			{
				AddLog("自动验证超时");
				await FinishTest();
			}
		}
	}

	private static string AppVersion()
	{
		Version v = System.Reflection.Assembly.GetExecutingAssembly().GetName().Version;
		return v == null ? "未知" : $"{v.Major}.{v.Minor}.{v.Build}";
	}

	private static string S(JsonElement e, string name, string fallback = "")
	{
		if (!e.TryGetProperty(name, out var value) || value.ValueKind == JsonValueKind.Null)
		{
			return fallback;
		}
		return value.ToString();
	}

	private static double N(JsonElement e, string name)
	{
		return OptionalNumber(e, name).GetValueOrDefault();
	}

	private static double? OptionalNumber(JsonElement e, string name)
	{
		if (!e.TryGetProperty(name, out var value) || value.ValueKind != JsonValueKind.Number || !value.TryGetDouble(out var value2))
		{
			return null;
		}
		return value2;
	}

	/// <summary>内壁亮度读数：光源偏离标定值时，焊缝判据会整体漂移，先看这个再怀疑算法。</summary>
	private void UpdateImagingQuality(JsonElement e)
	{
		JsonElement img = default(JsonElement);
		if (!e.TryGetProperty("imaging", out img) || img.ValueKind != JsonValueKind.Object)
		{
			ImagingQuality.Text = "成像 —";
			ImagingQuality.Foreground = new SolidColorBrush(Color.FromRgb(0x9E, 0xB0, 0xC6));
			return;
		}
		double? num = OptionalNumber(img, "inner_p95");
		double? num2 = OptionalNumber(img, "saturation_pct");
		if (!num.HasValue || num.Value <= 0.0)
		{
			ImagingQuality.Text = "成像 —";
			ImagingQuality.Foreground = new SolidColorBrush(Color.FromRgb(0x9E, 0xB0, 0xC6));
			return;
		}
		double value = num.Value;
		double num3 = num2 ?? 0.0;
		double num4 = (246.0 / value - 1.0) * 100.0;
		string text;
		Brush foreground;
		if (value < 30.0)
		{
			ImagingQuality.Text = "内壁未对准，亮度读数无效";
			ImagingQuality.Foreground = Brushes.Orange;
			return;
		}
		// 口径同对中辅助：语料 P95 中位 246、最低 234，饱和黑焊缝 1~3% / 白焊缝可到 13%。
		if (num3 > 25.0)
		{
			text = "过曝风险";
			foreground = Brushes.OrangeRed;
		}
		else if (value >= 236.0)
		{
			text = "正常";
			foreground = Brushes.MediumSpringGreen;
		}
		else if (value >= 225.0)
		{
			text = $"略低，可提高 {num4:F0}%";
			foreground = Brushes.Gold;
		}
		else
		{
			text = $"偏暗，提高 {num4:F0}%";
			foreground = Brushes.Orange;
		}
		ImagingQuality.Text = $"内壁 {value:F0} · 饱和 {num3:F1}% · {text}";
		ImagingQuality.Foreground = foreground;
	}

	/// <summary>对中辅助里的光源读数：调光源是连续动作，按取流的 5fps 刷新，别等 1fps 的算法结果。</summary>
	private void UpdateLiveBrightness(JsonElement e)
	{
		double? num = OptionalNumber(e, "inner_p95");
		double? num2 = OptionalNumber(e, "saturation_pct");
		string text = S(e, "frame_num");
		string text2 = ((text.Length > 4) ? text.Substring(text.Length - 4) : text);
		if (!num.HasValue || num.Value <= 0.0)
		{
			if (num2.HasValue && num2.Value >= 30.0)
			{
				// 整屏发白时圆心也找不到：先报过曝，否则一直显示「等待定位」，
				// 操作员以为功能坏了，继续加光只会更糟。
				LiveBrightness.Text = "过曝";
				LiveBrightness.Foreground = Brushes.OrangeRed;
				LiveBrightnessNote.Text = $"画面整体饱和 {num2.Value:F0}%，先降低光源到 6~15%；圆心要等亮度降下来才找得到 · 帧 {text2}";
			}
			else
			{
				LiveBrightness.Text = "等待定位…";
				LiveBrightness.Foreground = new SolidColorBrush(Color.FromRgb(0x8F, 0xA3, 0xBC));
				LiveBrightnessNote.Text = "正在找管端圆心（约 1 秒）；若一直不动，把管端调进画面中央";
			}
			return;
		}
		double value = num.Value;
		double num3 = num2 ?? 0.0;
		// 以语料实测中位 246 为目标，不再以 255 为目标：234~255 都能正常判，
		// 拿 255 当基准会让正常帧也被提示「提高 9%」，现场越调越过曝。
		double num4 = (246.0 / value - 1.0) * 100.0;
		double? num5 = OptionalNumber(e, "radius_px");
		string text3 = (num5.HasValue ? $"R{num5.Value:F0}" : "R—");
		if (value < 30.0)
		{
			// 环带基本全黑：圆心没落在管上，这时候换算出来的「提高 254%」是假的。
			LiveBrightness.Text = "未落在管壁";
			LiveBrightness.Foreground = new SolidColorBrush(Color.FromRgb(0x8F, 0xA3, 0xBC));
			LiveBrightnessNote.Text = $"圆心没对准管端，把管端调进画面中央 · {text3} · 帧 {text2}";
			return;
		}
		LiveBrightness.Text = $"{value:F0} / {num3:F1}%";
		if (num3 > 25.0)
		{
			// 语料实测：黑焊缝饱和 1~3%，白焊缝可到 13%。超过 25% 才是过曝，
			// 不能拿 9% 当上限——内壁干净的管子本来就更亮。
			LiveBrightness.Foreground = Brushes.OrangeRed;
			LiveBrightnessNote.Text = $"过曝风险：饱和 {num3:F1}%，降低光源（语料黑焊缝 1~3%、白焊缝可到 13%）· {text3} · 帧 {text2}";
		}
		else if (value >= 236.0)
		{
			LiveBrightness.Foreground = Brushes.MediumSpringGreen;
			LiveBrightnessNote.Text = $"亮度正常 · 语料 P95 中位 246，234 以上都能正常判 · {text3} · 帧 {text2}";
		}
		else if (value >= 225.0)
		{
			LiveBrightness.Foreground = Brushes.Gold;
			LiveBrightnessNote.Text = $"略低于典型值，可再提高约 {num4:F0}%（参考 246）· {text3} · 帧 {text2}";
		}
		else
		{
			LiveBrightness.Foreground = Brushes.Orange;
			LiveBrightnessNote.Text = $"偏暗（低于 225），建议提高约 {num4:F0}%（参考 246）· {text3} · 帧 {text2}";
		}
	}

	private void SetBrakeState(bool? value, string? reason = null)
	{
		BrakeState.Text = ((!value.HasValue) ? ("当前刹车：" + (reason ?? "状态未知")) : (value.Value ? "当前刹车：已刹车（true）" : "当前刹车：停止刹车（false）"));
		BrakeState.Foreground = ((!value.HasValue) ? new SolidColorBrush(Color.FromRgb(169, 186, 207)) : (value.Value ? Brushes.Gold : Brushes.MediumSpringGreen));
	}

	private void ReadBrakeState(JsonElement e)
	{
		JsonElement value = default(JsonElement);
		bool flag = S(e, "output_node") != "LineInverter" || !e.TryGetProperty("output_readback", out value);
		if (!flag)
		{
			JsonValueKind valueKind = value.ValueKind;
			bool flag2 = valueKind - 5 <= JsonValueKind.Object;
			flag = !flag2;
		}
		if (flag)
		{
			SetBrakeState(null);
		}
		else
		{
			SetBrakeState(value.GetBoolean());
		}
	}

	private async void HandleEvent(JsonElement e)
	{
		string text = S(e, "event");
		if (testLive && text != "preview")
		{
			testEvents.Add(e.Clone());
		}
		if (text == "cameras")
		{
			OnCameras(e);
			return;
		}
		if (text == "maintenance")
		{
			OnMaintenance(e);
			return;
		}
		bool flag = testImageSaving;
		if (flag)
		{
			bool flag2;
			switch (text)
			{
			case "connected":
			case "disconnected":
			case "configured":
			case "archive_settings_changed":
			case "archive_progress":
				flag2 = true;
				break;
			default:
				flag2 = false;
				break;
			}
			flag = flag2;
		}
		if (flag)
		{
			testEvents.Add(e.Clone());
		}
		if (text == null)
		{
			return;
		}
		if (text == "fault_preview")
		{
			// 失败帧也要出图。以前只有成功帧才发 preview，一旦失败界面就挂着上一根的
			// 图和角度，现场看到"有图"会以为这根已经算过了。
			currentId = S(e, "id");
			// 原图优先：现场要先看这一帧拍到了什么（是不是全黑、是不是被挡），
			// 再决定要不要看带说明条的结果图。两张都留在内存里，按钮切换。
			ShowPreviewImages(DecodeJpeg(S(e, "source_image")), DecodeJpeg(S(e, "image")),
				S(e, "dark", "false") == "true", preferSource: true);
			string faultBoard = S(e, "candidates_image");
			if (faultBoard.Length > 0)
			{
				using MemoryStream boardStream = new MemoryStream(Convert.FromBase64String(faultBoard));
				BitmapImage boardBitmap = new BitmapImage();
				boardBitmap.BeginInit();
				boardBitmap.CacheOption = BitmapCacheOption.OnLoad;
				boardBitmap.StreamSource = boardStream;
				boardBitmap.EndInit();
				boardBitmap.Freeze();
				CandidatePreview.Source = boardBitmap;
			}
			else
			{
				CandidatePreview.Source = null;
			}
			Angle.Text = "—";
			AngleNote.Text = "";
			WaitTime.Text = "—";
			WaitNote.Text = "";
			Judge.Text = S(e, "title", "检测失败");
			Judge.Foreground = Brushes.OrangeRed;
			// 失败也必须说清是哪一步断的：detail 是算法原话（例如「焊缝只有单侧边缘：
			// 成对阶跃支持率 0.31 < 0.35（带宽 10.5°）」），没有它现场只能看到「检测失败」。
			string gwhy = S(e, "detail", "");
			Gap.Text = string.IsNullOrEmpty(gwhy) ? "本帧无可用候选" : "未通过：" + gwhy;
			Gap.Foreground = Brushes.OrangeRed;
			CandidateGrid.ItemsSource = null;
			AddLog("帧 " + S(e, "frame_num", "-") + "  " + S(e, "title", "检测失败")
				+ "｜原因：" + S(e, "cause", "未归类") + "｜处置：" + S(e, "advice", "看异常案例"));
			return;
		}
		if (text == "io_skip")
		{
			// 报警必须说清「到底哪儿不对」：标题给类别，第二行给原因，第三行给处置。
			// 以前第二行直接贴异常原文（「外圆亮→暗阶跃射线不足」），操作工看不懂。
			IoState.Text = S(e, "message", "本根定位失败，已安全急刹");
			IoState.Foreground = Brushes.OrangeRed;
			AddLog(IoState.Text);
			string frame = S(e, "frame_num", "-");
			bool dark = S(e, "dark", "false") == "true";
			bool braked = S(e, "brake_written", "false") == "true";
			string cause = S(e, "cause", "未归类");
			string advice = S(e, "advice", "看「异常案例」里这一帧的原图");
			// 默认不写刹车：没结果就不动 Line1，停车交给 PLC 超时报警 → 人工处理。
			string head = braked ? "已急刹并锁定" : "仅报警 · 未发刹车";
			ShowAlarm(dark ? ("画面全黑 · 帧 " + frame + " · " + head)
			               : ("检测失败 · 帧 " + frame + " · " + head),
			          "原因：" + cause,
			          "处置：" + advice + "｜"
			          + (braked
				          ? "Line1 已保持刹车、触发全部丢弃。处理好后：停止 → 启动。"
				          : "未发刹车信号，工件继续转，等 PLC 超时报警后人工处理。处理好：停止 → 启动。"),
			          true);
			return;
		}
		if (text == "io_locked")
		{
			// 锁定期间刹车一直保持、触发被忽略；操作员必须看到这条才不会被「工件不动」误导。
			IoState.Text = S(e, "message", "刹车已锁定，等待人工复位（点停止后再启动）");
			IoState.Foreground = Brushes.OrangeRed;
			AddLog(IoState.Text);
			if (AlarmBanner.Visibility == Visibility.Visible)
			{
				// 紧跟着故障报警来的锁定提示：顶部红条已经写着类别/原因/处置，
				// 不能再拿它盖掉——一盖，最关键的「到底哪儿不对」就没了。
				return;
			}
			ShowAlarm("刹车已锁定 · 等人工复位",
			          S(e, "message", "Line1 保持停车，Line0 触发全部丢弃；电机再转也不会松刹。"),
			          "点「停止」→ 处理该根 → 点「启动」。锁定期 Line1 每 2 秒读回一次，被复位会立刻报警。",
			          true);
			return;
		}
		if (text == "io_lock_lost")
		{
			// 最危险的一条：界面说「已锁定」，寄存器却被复位，等于刹车悄悄松开。
			IoState.Text = S(e, "message", "锁定期间 Line1 被复位，已重新写入");
			IoState.Foreground = Brushes.Red;
			AddLog(IoState.Text);
			ShowAlarm("刹车被复位！锁定已失效",
			          S(e, "message", "锁定期间读到的 Line1 值与停车值不一致，软件已重写。"),
			          "立即查 Line1 接线、PLC 侧是否在改这个输出、相机是否掉线重连；处理前不要继续生产。",
			          true);
			return;
		}
		if (text == "io_fault_blocked")
		{
			// 检测成功但停车计划被拒：以前只在日志里，人看不见；这类同样停在错位置。
			IoState.Text = S(e, "message", "停车计划被拒，已补急刹");
			IoState.Foreground = Brushes.Red;
			AddLog(IoState.Text);
			bool blockedBraked = S(e, "brake_written", "false") == "true";
			ShowAlarm("停车计划被拒 · 帧 " + S(e, "frame_num", "-")
				+ (blockedBraked ? " 已补急刹（停点不受控）" : " 未发刹车（工件继续转）"),
			          S(e, "block_cause", "") + "：" + S(e, "block_reason", "本周期没有生成刹车命令")
			          + "；焊缝是测到的，但软件没敢按它算停车时刻。",
			          S(e, "block_advice", "看异常案例里的原图与判据实测值。"), true);
			return;
		}
		if (text == "io_blocked")
		{
			// 没有刹车计划，且没进补急刹分支（未启用/已关闭）——必须让人当场看到。
			IoState.Text = "停车计划被拒：" + S(e, "block_code", "未知原因")
				+ " · " + S(e, "reason", "未记录原因");
			IoState.Foreground = Brushes.OrangeRed;
			AddLog(IoState.Text);
			ShowAlarm("停车计划被拒 · 未补急刹（fault_on_blocked 关闭或 Line1 未启用）",
			          IoState.Text, "工件会继续转，直到 PLC 超时。检查 io_stop 配置。", true);
			return;
		}
		if (text == "io_blocked_ignored" || text == "io_blocked_no_brake")
		{
			IoState.Text = S(e, "message", "停车计划被拒");
			IoState.Foreground = Brushes.OrangeRed;
			AddLog(IoState.Text);
			ShowAlarm("停车计划被拒 · 未补急刹", IoState.Text,
			          text == "io_blocked_no_brake" ? "Line1 未核对或未启用，补不了急刹。" : "按配置不补急刹。", false);
			return;
		}
		if (text == "fault_saved")
		{
			AddLog(S(e, "message", "异常帧已存证"));
			return;
		}
		switch (text.Length)
		{
		case 7:
		{
			char c = text[0];
			if ((uint)c <= 112u)
			{
				switch (c)
				{
				default:
					return;
				case 'p':
				{
					if (!(text == "preview") || !(S(e, "id") == currentId))
					{
						return;
					}
					// 主图默认给原图，结果图（带绿色检出线）留在内存里，右上按钮切换。
					ShowPreviewImages(DecodeJpeg(S(e, "source_image")), DecodeJpeg(S(e, "image")));
					string text2 = S(e, "candidates_image");
					if (text2 != null && text2.Length > 0)
					{
						using (MemoryStream streamSource2 = new MemoryStream(Convert.FromBase64String(text2)))
						{
							BitmapImage bitmapImage2 = new BitmapImage();
							bitmapImage2.BeginInit();
							bitmapImage2.CacheOption = BitmapCacheOption.OnLoad;
							bitmapImage2.StreamSource = streamSource2;
							bitmapImage2.EndInit();
							bitmapImage2.Freeze();
							CandidatePreview.Source = bitmapImage2;
							return;
						}
					}
					CandidatePreview.Source = null;
					return;
				}
				case 'i':
					break;
				}
				if (!(text == "io_hold"))
				{
					break;
				}
				goto IL_3246;
			}
			switch (c)
			{
			default:
				return;
			case 's':
				if (text == "started")
				{
					config = JsonNode.Parse(e.GetProperty("config").GetRawText()).AsObject();
					LoadSettings();
					dataDir = S(e, "data_dir");
					State.Text = "就绪 / 相机未连接";
					AddLog("算法服务已启动；结果目录 " + dataDir);
					if (!testImageSaving && !testStarted && (testLive || (config["auto_connect"]?.GetValue<bool>() ?? true)))
					{
						testStarted = true;
						AddLog("正在自动连接相机");
						await Send(new
						{
							command = "connect"
						});
					}
				}
				return;
			case 'w':
				break;
			}
			if (!(text == "warning"))
			{
				break;
			}
			goto IL_3279;
		}
		case 9:
			switch (text[3])
			{
			case 'n':
				if (text == "connected")
				{
					appliedTrigger = S(e, "trigger_source");
					connected = true;
					Footer.Text = $"{S(e, "model")}  /  SN {S(e, "serial")}    曝光 {S(e, "ExposureTime")} μs    增益 {S(e, "Gain")} dB";
					if (reconnectingAfterSave)
					{
						reconnectingAfterSave = false;
						SetSaveStatus("保存并应用成功；相机已按新触发源连接。", Brushes.MediumSpringGreen, inProgress: false);
					}
					RefreshControlState();
					AddLog($"相机已连接，参数读回一致，连接耗时 {N(e, "connect_ms"):F1} ms");
					if (testLive)
					{
						await Send(new
						{
							command = "benchmark",
							count = 5
						});
					}
					if (resumeIo && !ioResumed && config["camera"]?["trigger_source"]?.GetValue<string>() == "Line0" && config["io_stop"]?["enabled"]?.GetValue<bool>() != true)
					{
						ioResumed = true;
						await Send(new
						{
							command = "io_start"
						});
					}
				}
				break;
			case 't':
				if (text == "centering")
				{
					using (MemoryStream streamSource3 = new MemoryStream(Convert.FromBase64String(S(e, "image"))))
					{
						BitmapImage bitmapImage3 = new BitmapImage();
						bitmapImage3.BeginInit();
						bitmapImage3.CacheOption = BitmapCacheOption.OnLoad;
						bitmapImage3.StreamSource = streamSource3;
						bitmapImage3.EndInit();
						bitmapImage3.Freeze();
						CenteringPreview.Source = bitmapImage3;
					}
					CenteringStatus.Text = S(e, "status", "—");
					CenteringStatus.Foreground = (S(e, "status").StartsWith("稳定") ? Brushes.MediumSpringGreen : Brushes.Orange);
					OuterCenterText.Text = $"外圆中心：{N(e, "outer_center_x_px"):F1}, {N(e, "outer_center_y_px"):F1} px";
					InnerCenterText.Text = $"内圆中心：{N(e, "inner_center_x_px"):F1}, {N(e, "inner_center_y_px"):F1} px";
					OffsetText.Text = $"中心偏移：X {N(e, "offset_x_px"):F1} / Y {N(e, "offset_y_px"):F1} px";
					DistanceText.Text = $"中心距：{N(e, "center_distance_px"):F1} px";
					CenteringQuality.Text = $"质量：{N(e, "quality") * 100.0:F1}%";
					var item = new
					{
						File = S(e, "file", "实时采图"),
						Dx = $"{N(e, "offset_x_px"):F1}",
						Dy = $"{N(e, "offset_y_px"):F1}",
						Distance = $"{N(e, "center_distance_px"):F1}",
						Quality = $"{N(e, "quality") * 100.0:F1}%",
						Status = S(e, "status")
					};
					centeringRows.Add(item);
					CenteringGrid.ItemsSource = null;
					CenteringGrid.ItemsSource = centeringRows.ToList();
					AddLog($"对中辅助：中心距 {N(e, "center_distance_px"):F1} px，{S(e, "status")}");
				}
				break;
			case 'c':
				if (text == "benchmark")
				{
					AddLog($"{S(e, "count")} 帧实拍：平均 {N(e, "mean_ms"):F1} ms，P95 {N(e, "p95_ms"):F1} ms");
				}
				break;
			case 's':
				if (text == "io_status")
				{
					IoState.Text = S(e, "message");
					RefreshControlState();
					AddLog(IoState.Text);
				}
				break;
			}
			break;
		case 5:
			switch (text[0])
			{
			case 's':
				if (text == "stage")
				{
					State.Text = S(e, "message");
				}
				break;
			case 'r':
				if (text == "ready")
				{
					busy = false;
					SetLiveUi(liveActive);
					State.Text = (ioActive ? "等待Line0触发" : (connected ? "就绪 / 相机已连接" : "就绪 / 相机未连接"));
				}
				break;
			case 'e':
				if (text == "error")
				{
					if (savingImages)
					{
						ImageSavingFailed(S(e, "message"));
					}
					if (savingStorage)
					{
						StorageFailed(S(e, "message"));
					}
					if (savingSettings)
					{
						SetSaveStatus((reconnectingAfterSave ? "参数已保存，重连失败：" : "保存失败：") + S(e, "message"), Brushes.OrangeRed, inProgress: false);
						reconnectingAfterSave = false;
					}
					AddLog(S(e, "message"));
				}
				break;
			}
			break;
		case 12:
			switch (text[8])
			{
			default:
				return;
			case 'r':
				if (text == "live_started")
				{
					liveActive = true;
					SetLiveUi(active: true);
					CenteringStatus.Text = "实时取流中，等待算法结果…";
					CenteringStatus.Foreground = Brushes.Gold;
					LiveFrameText.Text = "算法结果帧：等待";
					LiveRawFrameText.Text = "原始显示帧：等待";
					LiveLatencyText.Text = "相机收帧到算法结果：等待";
					LiveBrightness.Text = "等待定位…";
					LiveBrightness.Foreground = new SolidColorBrush(Color.FromRgb(0x8F, 0xA3, 0xBC));
					LiveBrightnessNote.Text = "首次圆定位完成后开始读数";
					AddLog(S(e, "message"));
				}
				return;
			case 'v':
				if (text == "live_preview")
				{
					using (MemoryStream streamSource4 = new MemoryStream(Convert.FromBase64String(S(e, "image"))))
					{
						BitmapImage bitmapImage4 = new BitmapImage();
						bitmapImage4.BeginInit();
						bitmapImage4.CacheOption = BitmapCacheOption.OnLoad;
						bitmapImage4.StreamSource = streamSource4;
						bitmapImage4.EndInit();
						bitmapImage4.Freeze();
						LiveRawPreview.Source = bitmapImage4;
					}
					LiveRawFrameText.Text = "原始显示帧：" + S(e, "frame_num") + "（连续取流）";
					UpdateLiveBrightness(e);
				}
				return;
			case 'p':
				if (text == "live_stopped")
				{
					liveActive = false;
					SetLiveUi(active: false);
					LiveFrameText.Text = "算法结果帧：已停止";
					LiveRawFrameText.Text = "原始显示帧：已停止";
					LiveLatencyText.Text = "相机收帧到算法结果：—";
					if (LiveBrightness.Text != "—" && !LiveBrightness.Text.StartsWith("等待"))
					{
						LiveBrightnessNote.Text = LiveBrightnessNote.Text.Split('（')[0] + "（取流已停止，保留最后读数）";
					}
					AddLog(S(e, "message"));
				}
				return;
			case 'c':
				if (text == "disconnected")
				{
					SetBrakeState(null);
					connected = false;
					appliedTrigger = "";
					IoState.Text = S(e, "message", "相机已断开，触发联动未启动");
					SetLiveUi(liveActive);
					RefreshControlState();
					AddLog(IoState.Text);
				}
				return;
			case 'e':
				if (text == "io_triggered")
				{
					IoState.Text = "已收到Line0触发帧 " + S(e, "frame_num") + "，准备测角";
					AddLog(IoState.Text);
				}
				return;
			case 'l':
				break;
			}
			if (!(text == "io_cancelled"))
			{
				break;
			}
			goto IL_3246;
		case 11:
			switch (text[3])
			{
			case 'e':
			{
				if (!(text == "live_result"))
				{
					return;
				}
				using (MemoryStream streamSource5 = new MemoryStream(Convert.FromBase64String(S(e, "image"))))
				{
					BitmapImage bitmapImage5 = new BitmapImage();
					bitmapImage5.BeginInit();
					bitmapImage5.CacheOption = BitmapCacheOption.OnLoad;
					bitmapImage5.StreamSource = streamSource5;
					bitmapImage5.EndInit();
					bitmapImage5.Freeze();
					CenteringPreview.Source = bitmapImage5;
				}
				string text11 = S(e, "source_image");
				if (text11 != null && text11.Length > 0)
				{
					using MemoryStream streamSource6 = new MemoryStream(Convert.FromBase64String(text11));
					BitmapImage bitmapImage6 = new BitmapImage();
					bitmapImage6.BeginInit();
					bitmapImage6.CacheOption = BitmapCacheOption.OnLoad;
					bitmapImage6.StreamSource = streamSource6;
					bitmapImage6.EndInit();
					bitmapImage6.Freeze();
					LiveRawPreview.Source = bitmapImage6;
					LiveRawFrameText.Text = "算法对应原始帧：" + S(e, "frame_num") + "（与结果同帧）";
				}
				CenteringStatus.Text = S(e, "status", "—");
				CenteringStatus.Foreground = (S(e, "status").StartsWith("稳定") ? Brushes.MediumSpringGreen : Brushes.Orange);
				OuterCenterText.Text = $"外圆中心：{N(e, "outer_center_x_px"):F1}, {N(e, "outer_center_y_px"):F1} px";
				InnerCenterText.Text = $"内圆中心：{N(e, "inner_center_x_px"):F1}, {N(e, "inner_center_y_px"):F1} px";
				OffsetText.Text = $"中心偏移：X {N(e, "offset_x_px"):F1} / Y {N(e, "offset_y_px"):F1} px";
				DistanceText.Text = $"中心距：{N(e, "center_distance_px"):F1} px";
				CenteringQuality.Text = $"质量：{N(e, "quality") * 100.0:F1}%";
				LiveFrameText.Text = "算法结果帧：" + S(e, "frame_num") + "（图像与结果同帧）";
				LiveLatencyText.Text = $"相机收帧到算法结果：{N(e, "capture_to_result_ms"):F1} ms；算法：{N(e, "algorithm_ms"):F1} ms";
				UpdateLiveBrightness(e);
				return;
			}
			case 'n':
				if (text == "transmitted")
				{
					AddLog($"结果 {S(e, "id")} TCP 写入 {N(e, "send_call_ms"):F3} ms（接收端未确认）");
				}
				return;
			case 'f':
				if (text == "io_finished")
				{
					ioActive = false;
					SetLiveUi(liveActive);
					IoState.Text = S(e, "message");
					AddLog(IoState.Text);
				}
				return;
			case 'i':
				if (text == "io_interval")
				{
					IoState.Text = S(e, "message");
					AddLog(IoState.Text);
				}
				return;
			case 'p':
				break;
			default:
				return;
			}
			if (!(text == "io_prepared"))
			{
				break;
			}
			goto IL_3246;
		case 10:
			switch (text[3])
			{
			case 'e':
				if (text == "live_error")
				{
					// 单帧算不出外圆（过曝/遮挡）不是取流故障，别把整个状态刷成红色。
					bool perFrame = S(e, "kind") == "frame";
					CenteringStatus.Text = perFrame ? "本帧无法定位（取流正常）" : "实时取流异常";
					CenteringStatus.Foreground = perFrame ? Brushes.Gold : Brushes.OrangeRed;
					AddLog((perFrame ? "" : "实时取流异常：") + S(e, "message"));
				}
				return;
			case 'f':
				if (text == "configured")
				{
					SetBrakeState(null);
					connected = false;
					appliedTrigger = "";
					config = JsonNode.Parse(e.GetProperty("config").GetRawText()).AsObject();
					dataDir = S(e, "data_dir", dataDir);
					LoadSettings();
					reconnectingAfterSave = S(e, "reconnect_requested") == "True";
					SetSaveStatus(reconnectingAfterSave ? "参数已保存，正在按新触发源重连…" : "保存成功；参数已写入，采集前请重新连接相机。", reconnectingAfterSave ? Brushes.Gold : Brushes.MediumSpringGreen, reconnectingAfterSave);
					if (savingMaintenance)
					{
						savingMaintenance = false;
						MaintenanceStatus.Text = "清理设置已保存并生效。";
						MaintenanceStatus.Foreground = Brushes.MediumSpringGreen;
					}
					AddLog(S(e, "message"));
				}
				return;
			case 's':
				if (!(text == "io_started"))
				{
					if (text == "io_stopped")
					{
						bool faultStop = e.TryGetProperty("fault_stop", out var faultFlag) && faultFlag.ValueKind == JsonValueKind.True;
						if (faultStop)
						{
							IoState.Text = "⚠ " + S(e, "message", "定位失败：已急刹，停点不受控");
							IoState.Foreground = Brushes.OrangeRed;
							AddLog(IoState.Text);
							return;
						}
						double lateMs = N(e, "schedule_late_ms");
						double omegaAbs = Math.Abs(Number(Omega.Text).GetValueOrDefault());
						string shiftDeg = (omegaAbs > 0.0) ? $"，约 {lateMs * omegaAbs / 1000.0:F1}°" : "";
						// 迟到是常量延迟，已由 stop_shift_ms 标定吃掉；这里只报数值，不标红，
						// 免得每根都亮红反而把真正需要处理的「定位失败」淹掉。
						IoState.Text = $"Line1停车状态保持，调度偏差 {lateMs:F2} ms{shiftDeg}；请拍停稳图验收";
						IoState.Foreground = new SolidColorBrush(Color.FromRgb(240, 201, 120));
						AddLog(IoState.Text);
					}
				}
				else
				{
					ioActive = true;
					SetLiveUi(liveActive);
					IoState.Text = S(e, "message");
					AddLog(IoState.Text);
					// 启动联动 = 上一根的报警已经人工确认过，撤掉通栏。
					ClearAlarm();
				}
				return;
			case 'p':
				if (text == "io_planned")
				{
					IoState.Text = $"约 {N(e, "wait_s"):F3} 秒后执行Line1停车";
					AddLog(IoState.Text);
				}
				return;
			case 'b':
				break;
			default:
				return;
			}
			if (!(text == "io_blocked"))
			{
				break;
			}
			goto IL_3246;
		case 20:
			switch (text[0])
			{
			case 'c':
				if (text == "centering_batch_done")
				{
					CenteringBatchState.Text = $"历史测试完成：成功 {S(e, "passed")} 张，失败 {S(e, "failed")} 张";
				}
				break;
			case 'i':
				if (text == "image_saving_changed")
				{
					config["save_images"] = e.GetProperty("enabled").GetBoolean();
					config["save_raw"] = e.GetProperty("save_raw").GetBoolean();
					config["debug_enabled"] = e.GetProperty("debug_enabled").GetBoolean();
					DebugEnabled.IsChecked = config["debug_enabled"].GetValue<bool>();
					savingImages = false;
					SyncImageSaving();
					AddLog(S(e, "message"));
				}
				break;
			}
			break;
		case 15:
			switch (text[0])
			{
			case 'c':
				if (text == "centering_error")
				{
					AddLog("对中失败 " + S(e, "file") + "：" + S(e, "message"));
				}
				break;
			case 'i':
				if (text == "io_write_failed")
				{
					SetBrakeState(null);
					OutputState.Text = "Line1写入失败：" + S(e, "message") + "；实际状态未知";
					AddLog(OutputState.Text);
				}
				break;
			}
			break;
		case 8:
		{
			char c = text[3];
			if ((uint)c <= 101u)
			{
				switch (c)
				{
				default:
					return;
				case 'a':
					if (text == "io_armed")
					{
						IoState.Text = S(e, "message");
						AddLog(IoState.Text);
					}
					return;
				case 'e':
					break;
				}
				if (!(text == "io_error"))
				{
					break;
				}
			}
			else
			{
				if (c == 'h')
				{
					if (text == "archived")
					{
						if (S(e, "id") == currentId)
						{
							ArchiveState.Text = ((S(e, "image_saving_enabled") == "False") ? "存图已关闭；结果记录已保存" : $"后台归档完成  {N(e.GetProperty("timing"), "archive_ms"):F1} ms");
						}
						if (testLive && testEvents.Count((JsonElement v) => S(v, "event") == "archived") >= 5)
						{
							await FinishTest();
						}
					}
					break;
				}
				if (c != 'r')
				{
					if (c != 's' || !(text == "io_setup"))
					{
						break;
					}
					goto IL_3093;
				}
				if (!(text == "io_reset"))
				{
					break;
				}
			}
			goto IL_3246;
		}
		case 13:
			switch (text[0])
			{
			default:
				return;
			case 'b':
				if (text == "batch_started")
				{
					archiveSequence = (int)N(e, "command_seq");
					ArchiveCounts.Text = $"本批 C{archiveSequence:D6}：等待检测帧";
				}
				return;
			case 'a':
				break;
			}
			if (!(text == "archive_error"))
			{
				break;
			}
			goto IL_3279;
		case 6:
		{
			if (!(text == "result"))
			{
				break;
			}
			Preview.Source = null;
			CandidatePreview.Source = null;
			Placeholder.Visibility = Visibility.Visible;
			currentId = S(e, "id");
			Angle.Text = S(e, "angle_deg", "—") + "°";
			// 刀纹定位时下方候选表仍是暗带池的排名，两者会差很远（白4：候选 54.39°、
			// 输出 119.38°；1.1.52 起刀纹优先直接定位，差得更远）。不写明，现场会以为算错。
			AngleNote.Text = (S(e, "seam_angle_source") == "KNURL_PEAK")
				? "按刀纹峰定位（下方候选表仅供参考，可能不重合）" : "";
			// circle_status 是外圆拟合结论（PASS/REVIEW），seam_status 才是焊缝结论；
			// 1.1.41 起字段改名，避免把「焊缝未定位」读成「检测通过」。
			bool flag3 = S(e, "circle_status") == "PASS" && (S(e, "seam_status") == "LOCATED" || S(e, "seam_status") == "MATCHED");
			// 1.1.34：复核支路出的角度必须显式标黄，不能跟正常判决一样显示绿色「定位成功」，
			// 否则现场无法区分「可信」和「主判定没过、靠扰动投票捞回来的」。
			bool recheck = S(e, "seam_low_confidence") == "True";
			if (!flag3)
			{
				Judge.Text = "需复核";
				Judge.Foreground = Brushes.Orange;
			}
			else if (recheck)
			{
				// 措辞不用「低置信」：现场会读成「这根不可信/要废」，而它的意思是
				// 「主判定那条路没走通，靠带参数复核确认，已正常生成停车计划」。
				// 不再固定写 /4：4 组里几组实际通过了就写几组（有时只有 3 组可用）。
				string votes = S(e, "seam_recheck_votes", "");
				string agreed = votes.Contains("/") ? votes.Split('/')[0] : votes;
				Judge.Text = string.IsNullOrEmpty(agreed) ? "复核通过" : $"复核通过 · {agreed} 组支持";
				Judge.Foreground = Brushes.Gold;
			}
			else
			{
				Judge.Text = ((S(e, "seam_status") == "MATCHED") ? "匹配成功" : "定位成功");
				Judge.Foreground = Brushes.MediumSpringGreen;
			}
			// 焊缝形态（1.1.47）：现场口径就是「白焊缝 / 黑焊缝」——焊缝在图像上
			// 比周围亮还是暗。以前只能从角度和异常目录猜，现在每一帧直接写出来。
			// 未定位时不猜形态：算法那边 seam_form 有默认值「黑焊缝」，直接显示会把
			// 「没找到」说成「找到了黑的」。
			string form = S(e, "seam_form", "");
			if (!flag3)
			{
				SeamForm.Text = "形态 —（本帧未定位）";
				SeamForm.Foreground = Brushes.LightSlateGray;
			}
			else
			{
				if (form.Length == 0)
				{
					form = (S(e, "seam_polarity") == "bright") ? "白焊缝" : "黑焊缝";
				}
				SeamForm.Text = "形态 " + form;
				SeamForm.Foreground = (form == "白焊缝") ? Brushes.Khaki : Brushes.LightSteelBlue;
			}
			// 刀纹读数每帧都给（按最终角度算），门限随配置下发。
			// 判据只在「暗带三连不命中且暗带 base 不过门限」时参与改判，所以要把
			// 适用范围写清楚 —— 黑焊缝帧读到 2~3 是正常的，不是「该改判」。
			string hc = S(e, "seam_knurl_hc", "");
			string hcGate = S(e, "seam_knurl_gate", "");
			KnurlState.Text = string.IsNullOrEmpty(hc)
				? "刀纹 Hc_dt —（本帧无角度，未计算）"
				: ("刀纹 Hc_dt " + hc + (string.IsNullOrEmpty(hcGate) ? "" : "（门限 " + hcGate + "）")
					+ "　暗带站不住时才用于改判");
			KnurlState.Foreground = (!string.IsNullOrEmpty(hc) && !string.IsNullOrEmpty(hcGate)
				&& double.TryParse(hc, NumberStyles.Float, CultureInfo.InvariantCulture, out double hcv)
				&& double.TryParse(hcGate, NumberStyles.Float, CultureInfo.InvariantCulture, out double hcg)
				&& hcv >= hcg) ? Brushes.Gold : Brushes.LightSteelBlue;
			// 分差一直是按排序分算的（seam.py 的 margin），以前标「最佳与次佳分差」，
			// 与表里显示的「分数」并列时会被读成同一个量，标清楚。
			// 未通过时这里改显示「哪一道门限没过」——现场最需要的一句话就在 seam_error 里，
			// 以前只写「需复核」，人还得去翻异常案例目录。
			if (!flag3)
			{
				string why = S(e, "error", "");
				Gap.Text = string.IsNullOrEmpty(why)
					? "未给出角度：本帧没有可用焊缝候选（看「异常案例」里这一帧的原图）"
					: "未通过：" + why;
				Gap.Foreground = Brushes.Orange;
			}
			else
			{
				Gap.Text = "排序分之差（首选 − 次优）  " + S(e, "score_gap", "—")
					+ "　余量 " + S(e, "seam_relative_margin", "—") + "（门限 0.025）";
				Gap.Foreground = Brushes.Gold;
			}
			DataGrid candidateGrid = CandidateGrid;
			JsonElement value = e.GetProperty("candidates");
			candidateGrid.ItemsSource = (from e2 in value.EnumerateArray()
				select new
				{
					Rank = S(e2, "rank"),
					Angle = S(e2, "angle_deg") + "°",
					Score = S(e2, "score"),
					// 排序分才是决定名次的量；以前只显示「分数」，导致「首选 3/4 段」
					// 看起来输给「备选 4/4 段」，现场没法复核。
					SortScore = S(e2, "selection_score"),
					Bands = S(e2, "bands"),
					Label = S(e2, "label")
				}).ToList();
			JsonElement property = e.GetProperty("timing");
			string text3 = S(property, "source");
			object obj;
			switch (text3)
			{
			default:
				obj = $"离线解码          {N(property, "decode_ms"):F1} ms";
				break;
			case "CAMERA":
			case "STOPPED":
				obj = $"触发至完整收帧    {N(property, "trigger_to_frame_ms"):F1} ms";
				break;
			case "HARDWARE":
				obj = $"相机等待收帧      {N(property, "receive_wait_ms"):F1} ms（非触发延迟）";
				break;
			}
			string value2 = (string)obj;
			Timing.Text = $"{value2}\n初始外圆定位      {N(property, "initial_circle_ms"):F1} ms\n提取边缘 / 拟合   {N(property, "edge_collect_ms"):F1} / {N(property, "circle_fit_ms"):F1} ms\n外圆质量校验      {N(property, "circle_quality_ms"):F1} ms\n焊缝匹配 / 测角   {N(property, "seam_compute_ms"):F1} ms\n本帧处理至结果    {N(property, "input_to_result_ms"):F1} ms";
			if (S(property, "exposure_timestamp_verified") == "True")
			{
				Timing.Text += $"\n成像参考至收帧    {N(property, "image_to_receive_ms"):F1} ms\n整帧读出半区间  ±{N(property, "image_time_uncertainty_ms"):F1} ms（不判容差）";
			}
			UpdateImagingQuality(e);
			JsonElement property2 = e.GetProperty("motion");
			double? num = OptionalNumber(property2, "angle_at_output_deg");
			TextBlock outputAngle = OutputAngle;
			object text4;
			if (num.HasValue)
			{
				double valueOrDefault = num.GetValueOrDefault();
				text4 = $"{valueOrDefault:F2}°";
			}
			else
			{
				text4 = "—";
			}
			outputAngle.Text = (string)text4;
			OutputAngleNote.Text = (num.HasValue ? "按匀速推算\n上方0° / 下方180°" : ((text3 == "OFFLINE") ? "离线图片无拍摄时间，无法推算" : ((text3 == "STOPPED") ? "停稳照片，仅测静态角度" : (string.IsNullOrWhiteSpace(Omega.Text) ? "请填写工件角速度" : ((text3 == "HARDWARE") ? "成像时间轴待核对" : (string.IsNullOrWhiteSpace(ExposureDelay.Text) ? "请标定触发到曝光延迟" : S(property2, "motion_reason", "无法计算")))))));
			AngleLabel.Text = "焊缝测量角度";
			// 不清空 AngleNote：它写的是本帧结果（如「已按刀纹峰定位」），
			// 而 output 事件在 result 之后到达，清掉就等于没写。新一帧 result 会重设。
			WaitNote.Text = "";
			double? num2 = OptionalNumber(e, "wait_ms");
			double? num3 = OptionalNumber(property2, "constant_speed_arrival_from_receiver_ms") ?? OptionalNumber(property2, "constant_speed_arrival_from_output_ms");
			double? num4 = OptionalNumber(property2, "predicted_stop_after_output_ms");
			if (num2.HasValue)
			{
				double valueOrDefault2 = num2.GetValueOrDefault();
				WaitLabel.Text = "制动指令倒计时";
				WaitTime.Text = $"{valueOrDefault2:F0} ms";
				WaitTime.Foreground = Brushes.MediumSpringGreen;
			}
			else if (num3.HasValue)
			{
				double valueOrDefault3 = num3.GetValueOrDefault();
				double? targetDeg = OptionalNumber(property2, "target_angle_deg");
				WaitLabel.Text = (targetDeg.HasValue ? $"匀速到目标角 {targetDeg.Value:F0}°" : "匀速到目标角");
				WaitTime.Text = $"{valueOrDefault3:F0} ms";
				WaitTime.Foreground = Brushes.Gold;
			}
			else
			{
				WaitLabel.Text = "机械等待时间";
				WaitTime.Text = "未计算";
				WaitTime.Foreground = Brushes.Orange;
			}
			object obj2;
			if (num4.HasValue)
			{
				double valueOrDefault4 = num4.GetValueOrDefault();
				obj2 = $"预计停止到位 {valueOrDefault4:F0} ms；";
			}
			else
			{
				obj2 = "";
			}
			string text5 = (string)obj2;
			ArchiveState.Text = "结果已发布 / 后台生成预览及归档";
			MotionState.Text = text5 + S(e, "motion_note");
			if (e.TryGetProperty("io_stop", out var value3))
			{
				double? num5 = OptionalNumber(value3, "wait_s");
				WaitLabel.Text = "Line1停车等待";
				TextBlock waitTime = WaitTime;
				object text6;
				if (num5.HasValue)
				{
					double valueOrDefault5 = num5.GetValueOrDefault();
					text6 = $"{valueOrDefault5:F3} 秒";
				}
				else
				{
					text6 = "未计算";
				}
				waitTime.Text = (string)text6;
				TextBlock outputAngle2 = OutputAngle;
				double? num6 = OptionalNumber(value3, "angle_at_result_deg");
				object text7;
				if (num6.HasValue)
				{
					double valueOrDefault6 = num6.GetValueOrDefault();
					text7 = $"{valueOrDefault6:F2}°";
				}
				else
				{
					text7 = "—";
				}
				outputAngle2.Text = (string)text7;
				IoState.Text = S(value3, "reason");
			}
			if (e.TryGetProperty("view", out var value4))
			{
				AngleLabel.Text = S(value4, "angle_title", "焊缝测量角度");
				AngleNote.Text = S(value4, "angle_note");
				TextBlock angle = Angle;
				double? num6 = OptionalNumber(value4, "angle_deg");
				object text8;
				if (num6.HasValue)
				{
					double valueOrDefault7 = num6.GetValueOrDefault();
					text8 = $"{valueOrDefault7:F2}°";
				}
				else
				{
					text8 = "—";
				}
				angle.Text = (string)text8;
				if ((!e.TryGetProperty("io_stop", out var value5) || !OptionalNumber(value5, "wait_s").HasValue) && !num2.HasValue)
				{
					WaitLabel.Text = S(value4, "wait_title", "参考到位等待");
					TextBlock waitTime2 = WaitTime;
					num6 = OptionalNumber(value4, "wait_s");
					object text9;
					if (!num6.HasValue)
					{
						text9 = ((text3 == "STOPPED") ? "—" : "未计算");
					}
					else
					{
						double valueOrDefault8 = num6.GetValueOrDefault();
						text9 = $"{valueOrDefault8:F3} 秒";
					}
					waitTime2.Text = (string)text9;
					WaitTime.Foreground = Brushes.Gold;
					WaitNote.Text = ((S(value4, "timing_source") == "ANGLE_ONLY") ? "从图像时刻起算\n未扣除处理耗时" : S(value4, "reason"));
					MotionState.Text = S(value4, "reason") + "；" + S(e, "motion_note");
				}
				else
				{
					WaitNote.Text = ((S(e, "mechanical_command_valid") == "True") ? "本帧结果发布时的剩余秒数" : "仅预测；Line1尚未执行");
				}
				if (!num.HasValue)
				{
					num6 = OptionalNumber(value4, "angle_at_result_deg");
					if (num6.HasValue)
					{
						double valueOrDefault9 = num6.GetValueOrDefault();
						OutputAngle.Text = $"{valueOrDefault9:F2}°";
						OutputAngleNote.Text = "已核对成像时刻\n按匀速推算";
					}
				}
				if (value4.TryGetProperty("image_stop_title", out value))
				{
					WaitLabel.Text = S(value4, "image_stop_title");
					TextBlock waitTime3 = WaitTime;
					num6 = OptionalNumber(value4, "image_stop_wait_s");
					object text10;
					if (!num6.HasValue)
					{
						text10 = ((text3 == "STOPPED") ? "—" : "未计算");
					}
					else
					{
						double valueOrDefault10 = num6.GetValueOrDefault();
						text10 = $"{valueOrDefault10:F3} 秒";
					}
					waitTime3.Text = (string)text10;
					WaitTime.Foreground = Brushes.Gold;
					WaitNote.Text = S(value4, "image_stop_note");
				}
			}
			AddLog($"帧 {currentId}  {Judge.Text}  角度 {Angle.Text}  总耗时 {N(property, "input_to_result_ms"):F1} ms  " + S(e, "error"));
			break;
		}
		case 21:
			if (text == "centering_batch_start")
			{
				centeringRows.Clear();
				CenteringGrid.ItemsSource = null;
				CenteringBatchState.Text = "历史测试：共 " + S(e, "count") + " 张，正在处理…";
			}
			break;
		case 16:
			if (text == "archive_progress")
			{
				if ((int)N(e, "command_seq") >= archiveSequence)
				{
					archiveSequence = (int)N(e, "command_seq");
					ArchiveCounts.Text = $"本批 C{archiveSequence:D6}：结果 {N(e, "results")} 帧 / 已存图 {N(e, "saved")} 帧 / 存图关闭 {N(e, "disabled")} 帧 / 待存 {N(e, "pending")} 帧 / 失败 {N(e, "failed")} 帧";
					ArchiveCounts.Foreground = ((N(e, "failed") > 0.0) ? Brushes.OrangeRed : Brushes.LightSlateGray);
				}
				if (!string.IsNullOrEmpty(S(e, "error")))
				{
					AddLog("存图 " + S(e, "id") + "：" + S(e, "error"));
				}
			}
			break;
		case 24:
			if (text == "archive_settings_changed")
			{
				config["data_dir"] = S(e, "data_dir");
				config["debug_enabled"] = e.GetProperty("debug_enabled").GetBoolean();
				config["save_raw"] = e.GetProperty("save_raw").GetBoolean();
				dataDir = S(e, "run_dir");
				DataDir.Text = S(e, "data_dir");
				DebugEnabled.IsChecked = config["debug_enabled"].GetValue<bool>();
				savingStorage = false;
				SyncImageSaving();
				SetLiveUi(liveActive);
				StorageStatus.Text = "已生效：" + S(e, "root") + "\n" + S(e, "message");
				StorageStatus.Foreground = Brushes.MediumSpringGreen;
				AddLog(StorageStatus.Text);
			}
			break;
		case 19:
			if (text == "io_trigger_released")
			{
				IoState.Text = S(e, "message");
				AddLog(IoState.Text);
			}
			else if (text == "maintenance_skipped")
			{
				// 1.1.54：目录被占用删不掉时不再中断整批，这里留一条日志便于现场追。
				AddLog(S(e, "message", "目录被占用，已跳过"));
			}
			break;
		case 18:
			if (text == "io_write_requested")
			{
				SetBrakeState(null, "未知（写入中）");
				OutputState.Text = $"Line1 {S(e, "output_node", "未记录节点")} 请求值：{S(e, "requested_output_value")}；等待SDK写入与读回";
				AddLog(OutputState.Text);
			}
			else if (text == "seam_judge_changed")
			{
				// 刀纹门限热更新：只写 config.json 的 seam 节点，不断相机、不动停车输出。
				savingSeamJudge = false;
				SaveSeamJudgeButton.IsEnabled = true;
				bool reached = e.TryGetProperty("bright_knurl_hc", out JsonElement hcValue)
					&& hcValue.ValueKind == JsonValueKind.Number;
				if (reached)
				{
					double hcNow = hcValue.GetDouble();
					KnurlHc.Text = hcNow.ToString("0.##", CultureInfo.InvariantCulture);
					if (config["seam"] is JsonObject seamNode)
					{
						seamNode["bright_knurl_hc"] = hcNow;
					}
				}
				SeamJudgeStatus.Text = S(e, "message", "刀纹门限已保存，下一帧生效。");
				SeamJudgeStatus.Foreground = Brushes.MediumSpringGreen;
				AddLog(SeamJudgeStatus.Text);
			}
			break;
		case 17:
			if (!(text == "io_write_readback"))
			{
				break;
			}
			goto IL_3093;
		case 14:
			if (text == "run_dir_rolled")
			{
				// 1.1.54：跨天自动切目录，这里同步「打开结果目录」的目标路径。
				dataDir = S(e, "run_dir");
				AddLog("数据目录已跨天切换：" + S(e, "run_dir"));
			}
			break;
		case 22:
		case 23:
			break;
			IL_3246:
			IoState.Text = S(e, "message");
			AddLog(IoState.Text);
			break;
			IL_3093:
			ReadBrakeState(e);
			OutputState.Text = $"Line1 {S(e, "output_node", "未记录节点")}：{S(e, "previous_output_value", "未知")} → {S(e, "output_value")}；SDK读回 {S(e, "output_readback")}；实际电压未测量";
			AddLog(OutputState.Text);
			break;
			IL_3279:
			AddLog(S(e, "message"));
			break;
		}
	}

	private async Task Send(object cmd)
	{
		try
		{
			busy = true;
			SetLiveUi(liveActive);
			await engine.Send(cmd);
		}
		catch (Exception ex)
		{
			busy = false;
			SetLiveUi(liveActive);
			if (savingSettings)
			{
				SetSaveStatus("保存失败：" + ex.Message, Brushes.OrangeRed, inProgress: false);
			}
			AddLog(ex.Message);
		}
	}

	private async void Connect(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "connect"
		});
	}

	private async void Disconnect(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "disconnect"
		});
	}

	private async void Capture(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "capture"
		});
	}

	private async void Benchmark(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "benchmark",
			count = 10
		});
	}

	private void SyncImageSaving()
	{
		CheckBox saveImages = SaveImages;
		JsonNode? jsonNode = config["save_images"];
		int value;
		if (jsonNode == null)
		{
			JsonNode? jsonNode2 = config["save_raw"];
			value = (((jsonNode2 != null && jsonNode2.GetValue<bool>()) || (config["debug_enabled"]?.GetValue<bool>() ?? false)) ? 1 : 0);
		}
		else
		{
			value = (jsonNode.GetValue<bool>() ? 1 : 0);
		}
		saveImages.IsChecked = (byte)value != 0;
		SaveImages.IsEnabled = !savingImages && !savingStorage && !savingSettings && !closing;
		TextBlock imageSaveState = ImageSaveState;
		object text;
		if (SaveImages.IsChecked != true)
		{
			text = "已关闭";
		}
		else
		{
			JsonNode? jsonNode3 = config["debug_enabled"];
			// 1.1.44 起不再存候选图与逐帧 JSON：每帧只有 raw.bmp + 结果.jpg。
			text = ((jsonNode3 != null && jsonNode3.GetValue<bool>()) ? "含中间结果图" : "原图 / 结果图");
		}
		imageSaveState.Text = (string)text;
		ImageSaveState.Foreground = ((SaveImages.IsChecked == true) ? Brushes.MediumSpringGreen : Brushes.LightSlateGray);
	}

	private void ImageSavingFailed(string reason)
	{
		savingImages = false;
		SyncImageSaving();
		ImageSaveState.Text = "切换失败";
		ImageSaveState.Foreground = Brushes.OrangeRed;
		AddLog("存图开关未生效，已恢复原状态：" + reason);
	}

	private async void SaveImagesClicked(object sender, RoutedEventArgs e)
	{
		if (savingImages || savingStorage || closing)
		{
			return;
		}
		bool valueOrDefault = SaveImages.IsChecked == true;
		savingImages = true;
		SaveImages.IsEnabled = false;
		ImageSaveState.Text = "应用中…";
		ImageSaveState.Foreground = Brushes.Gold;
		try
		{
			await engine.Send(new
			{
				command = "set_image_saving",
				enabled = valueOrDefault
			});
		}
		catch (Exception ex)
		{
			ImageSavingFailed(ex.Message);
		}
	}

	private void BrowseData(object sender, RoutedEventArgs e)
	{
		OpenFolderDialog openFolderDialog = new OpenFolderDialog
		{
			Title = "选择存图根目录"
		};
		if (openFolderDialog.ShowDialog() == true)
		{
			DataDir.Text = openFolderDialog.FolderName;
		}
	}

	private void StorageFailed(string reason)
	{
		savingStorage = false;
		SetLiveUi(liveActive);
		StorageStatus.Text = "保存失败，原设置仍生效：" + reason;
		StorageStatus.Foreground = Brushes.OrangeRed;
	}

	private async void SaveStorage(object sender, RoutedEventArgs e)
	{
		if (savingStorage || savingSettings || savingImages || busy || closing)
		{
			return;
		}
		savingStorage = true;
		SetLiveUi(liveActive);
		StorageStatus.Text = "正在验证目录并保存…";
		StorageStatus.Foreground = Brushes.Gold;
		try
		{
			await engine.Send(new
			{
				command = "set_archive_settings",
				data_dir = DataDir.Text.Trim(),
				debug_enabled = (DebugEnabled.IsChecked == true)
			});
		}
		catch (Exception ex)
		{
			StorageFailed(ex.Message);
		}
	}

	private async void SaveSeamJudge(object sender, RoutedEventArgs e)
	{
		// 只改刀纹门限：不停采集、不重连相机。现场调这个数大多发生在
		// 「白焊缝偶尔判错」的时候，断一次相机就停一次线。
		if (savingSeamJudge || closing)
		{
			return;
		}
		string raw = KnurlHc.Text.Trim();
		if (!double.TryParse(raw, NumberStyles.Float, CultureInfo.InvariantCulture, out double hc)
			|| hc < 1.0 || hc > 10.0)
		{
			SeamJudgeStatus.Text = "刀纹门限必须是 1.0~10.0 之间的数字（白焊缝实测 3.03~6.03，黑焊缝候选最高 2.80）。";
			SeamJudgeStatus.Foreground = Brushes.OrangeRed;
			return;
		}
		savingSeamJudge = true;
		SaveSeamJudgeButton.IsEnabled = false;
		SeamJudgeStatus.Text = "正在保存判据…";
		SeamJudgeStatus.Foreground = Brushes.Gold;
		try
		{
			await engine.Send(new
			{
				command = "set_seam_judge",
				bright_knurl_hc = hc
			});
		}
		catch (Exception ex)
		{
			savingSeamJudge = false;
			SaveSeamJudgeButton.IsEnabled = true;
			SeamJudgeStatus.Text = "保存失败：" + ex.Message;
			SeamJudgeStatus.Foreground = Brushes.OrangeRed;
			AddLog(SeamJudgeStatus.Text);
		}
	}

	private void StartupChanged(object s, RoutedEventArgs e)
	{
		if (!startupReady)
		{
			return;
		}
		try
		{
			LocalSettings.AutoStart = AutoStart.IsChecked == true;
			LocalSettings.StartMaximized = StartMaximized.IsChecked == true;
			StartupStatus.Text = (LocalSettings.AutoStart ? "开机自启动已启用" : "开机自启动未启用") + (LocalSettings.StartMaximized ? "；下次启动最大化" : "；下次启动按原窗口尺寸");
			StartupStatus.Foreground = Brushes.MediumSpringGreen;
			AddLog("启动设置已更新：" + StartupStatus.Text);
		}
		catch (Exception ex)
		{
			StartupStatus.Text = "启动设置写入失败：" + ex.Message;
			StartupStatus.Foreground = Brushes.OrangeRed;
			AddLog(StartupStatus.Text);
		}
	}

	private async void SaveMaintenance(object s, RoutedEventArgs e)
	{
		if (busy || savingMaintenance)
		{
			MaintenanceStatus.Text = "暂不能保存：检测正在进行，请等待本轮结束。";
			MaintenanceStatus.Foreground = Brushes.Orange;
			return;
		}
		JsonObject json;
		try
		{
			json = config.DeepClone().AsObject();
			JsonObject mnt = json["maintenance"]?.AsObject() ?? new JsonObject();
			mnt["enabled"] = CleanEnabled.IsChecked == true;
			mnt["keep_days"] = int.Parse(KeepDays.Text.Trim());
			mnt["min_free_gb"] = double.Parse(MinFreeGb.Text.Trim(), CultureInfo.InvariantCulture);
			mnt["check_interval_min"] = int.Parse(CheckInterval.Text.Trim());
			json["maintenance"] = mnt;
		}
		catch (Exception ex)
		{
			MaintenanceStatus.Text = "参数格式错误：" + ex.Message;
			MaintenanceStatus.Foreground = Brushes.OrangeRed;
			return;
		}
		savingMaintenance = true;
		MaintenanceStatus.Text = "正在校验并保存清理设置…";
		MaintenanceStatus.Foreground = Brushes.Gold;
		await Send(new
		{
			command = "configure",
			config = json,
			reconnect = false
		});
	}

	private async void CheckDisk(object s, RoutedEventArgs e)
	{
		if (busy)
		{
			DiskStatus.Text = "检测进行中，请稍后再检查。";
			DiskStatus.Foreground = Brushes.Orange;
			return;
		}
		DiskStatus.Text = "正在检查磁盘（只统计，不删除）…";
		DiskStatus.Foreground = Brushes.Gold;
		await Send(new
		{
			command = "maintenance",
			dry_run = true
		});
	}

	private void OnMaintenance(JsonElement e)
	{
		double free = N(e, "free_gb");
		double total = N(e, "total_gb");
		int history = (int)N(e, "history");
		double need = N(e, "min_free_gb");
		double shortage = N(e, "shortage_gb");
		bool dry = e.TryGetProperty("dry_run", out JsonElement dryFlag) && dryFlag.ValueKind == JsonValueKind.True;
		string message = S(e, "message", "磁盘检查完成");
		DiskStatus.Text = message + "；历史运行记录 " + history + " 个；磁盘剩余 " + free.ToString("F1") + " / " + total.ToString("F1") + " GB";
		// 1.1.54：颜色按配置的 min_free_gb 判，不再硬编码 5 GB；清理后仍有缺口时标红。
		if (shortage > 0.0)
		{
			DiskStatus.Foreground = Brushes.OrangeRed;
		}
		else if (need > 0.0 && free < need)
		{
			DiskStatus.Foreground = Brushes.Orange;
		}
		else
		{
			DiskStatus.Foreground = Brushes.LightSteelBlue;
		}
		AddLog((dry ? "磁盘预览：" : "磁盘检查：") + message);
	}

	private async void OpenImage(object s, RoutedEventArgs e)
	{
		OpenFileDialog openFileDialog = new OpenFileDialog
		{
			Filter = "图片|*.bmp;*.png;*.jpg;*.jpeg;*.tif;*.tiff"
		};
		if (openFileDialog.ShowDialog() == true)
		{
			await Send(new
			{
				command = "file",
				path = openFileDialog.FileName
			});
		}
	}

	private async void CenteringImage(object s, RoutedEventArgs e)
	{
		OpenFileDialog openFileDialog = new OpenFileDialog
		{
			Filter = "图片|*.bmp;*.png;*.jpg;*.jpeg;*.tif;*.tiff"
		};
		if (openFileDialog.ShowDialog() == true)
		{
			await Send(new
			{
				command = "centering_file",
				path = openFileDialog.FileName
			});
		}
	}

	private async void CenteringFolder(object s, RoutedEventArgs e)
	{
		OpenFolderDialog openFolderDialog = new OpenFolderDialog
		{
			Title = "选择历史图片文件夹"
		};
		if (openFolderDialog.ShowDialog() == true)
		{
			await Send(new
			{
				command = "centering_folder",
				path = openFolderDialog.FolderName
			});
		}
	}

	private async void CenteringCapture(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "centering_capture"
		});
	}

	private async void CenteringLiveStart(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "live_start"
		});
	}

	private async void CenteringLiveStop(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "live_stop"
		});
	}

	private async void IoStart(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "io_start"
		});
	}

	private async void IoStop(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "io_stop"
		});
	}

	private async void IoToggle(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = (ioActive ? "io_stop" : "io_start")
		});
	}

	private async void IoReset(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "io_reset"
		});
	}

	private async void StoppedCapture(object s, RoutedEventArgs e)
	{
		await Send(new
		{
			command = "stopped_capture",
			stationary_confirmed = true
		});
	}

	private async void OpenFolder(object s, RoutedEventArgs e)
	{
		OpenFolderDialog openFolderDialog = new OpenFolderDialog
		{
			Title = "选择待验证图片文件夹"
		};
		if (openFolderDialog.ShowDialog() == true)
		{
			await Send(new
			{
				command = "folder",
				path = openFolderDialog.FolderName
			});
		}
	}

	private void OpenResults(object s, RoutedEventArgs e)
	{
		if (Directory.Exists(dataDir))
		{
			Process.Start(new ProcessStartInfo(dataDir)
			{
				UseShellExecute = true
			});
		}
	}

	private string Setting(JsonNode? node, string key)
	{
		return node?[key]?.ToString() ?? "";
	}

	private static string TriggerName(string source)
	{
		if (!(source == "Line0"))
		{
			if (!(source == "Software"))
			{
				return "未应用";
			}
			return "软件触发";
		}
		return "Line0上升沿触发";
	}

	private void TriggerChanged(object sender, SelectionChangedEventArgs e)
	{
		if (config.Count > 0)
		{
			RefreshControlState();
		}
	}

	private void RefreshControlState()
	{
		string text = Setting(config["camera"], "trigger_source");
		string text2 = TriggerSource.SelectedValue as string;
		AppliedTriggerState.Text = (connected ? ("相机实际触发源：" + TriggerName(appliedTrigger)) : ("已保存：" + TriggerName(text) + "；相机未连接"));
		if (text2 != null && text2 != text)
		{
			TextBlock appliedTriggerState = AppliedTriggerState;
			appliedTriggerState.Text = appliedTriggerState.Text + "；待保存选择：" + TriggerName(text2);
		}
		JsonNode jsonNode = config["io_stop"];
		List<string> list = new List<string>();
		if (jsonNode?["driver_verified"]?.GetValue<bool>() != true)
		{
			list.Add("驱动回路核对");
		}
		if (jsonNode?["stop_value"] == null)
		{
			list.Add("停车软件值true/false");
		}
		if (jsonNode?["timing_verified"]?.GetValue<bool>() != true || jsonNode?["exposure_offset_ms"] == null)
		{
			list.Add("成像时间轴核对");
		}
		ParkingState.Text = ((jsonNode?["enabled"]?.GetValue<bool>() != true) ? "自动停车未启用；当前仅测量" : (((text == "Software") ? "软件触发仅测量，自动停车未执行；" : "自动停车条件：") + ((list.Count > 0) ? ("待完成 " + string.Join("、", list)) : "配置项已填写；实际停车须现场验收")));
	}

	private void SetLiveUi(bool active)
	{
		liveActive = active;
		bool flag = !active && !ioActive && !busy;
		bool isEnabled = flag && connected && appliedTrigger == "Software";
		Actions.IsEnabled = flag;
		DataDir.IsEnabled = !active && !ioActive && !busy && !savingStorage && !savingSettings;
		BrowseDataButton.IsEnabled = DataDir.IsEnabled;
		SaveStorageButton.IsEnabled = !busy && !savingStorage && !savingSettings && !savingImages && !closing;
		DebugEnabled.IsEnabled = SaveStorageButton.IsEnabled;
		SaveMaintenanceButton.IsEnabled = !busy && !savingMaintenance && !savingSettings && !closing;
		CheckDiskButton.IsEnabled = !busy && !closing;
		SaveImages.IsEnabled = !savingImages && !savingStorage && !savingSettings && !closing;
		IoToggleText.Text = (ioActive ? "停止" : "启动");
		IoToggleText.FontWeight = (ioActive ? FontWeights.Bold : FontWeights.SemiBold);
		IoToggleButton.Background = new SolidColorBrush(ioActive ? Color.FromRgb(164, 54, 54) : Color.FromRgb(23, 119, 103));
		IoToggleButton.IsEnabled = !closing && !busy && (ioActive || (flag && connected && appliedTrigger == "Line0"));
		ConnectButton.IsEnabled = flag;
		DisconnectButton.IsEnabled = flag && connected;
		CaptureButton.IsEnabled = isEnabled;
		BenchmarkButton.IsEnabled = isEnabled;
		OpenImageButton.IsEnabled = flag;
		OpenFolderButton.IsEnabled = flag;
		OpenResultsButton.IsEnabled = flag;
		CenteringImageButton.IsEnabled = flag;
		CenteringFolderButton.IsEnabled = flag;
		CenteringCaptureButton.IsEnabled = isEnabled;
		CenteringLiveStartButton.IsEnabled = isEnabled;
		CenteringLiveStopButton.IsEnabled = active;
		IoStartButton.IsEnabled = flag && connected && appliedTrigger == "Line0";
		IoStopButton.IsEnabled = ioActive && !busy;
		IoResetButton.IsEnabled = flag && connected && appliedTrigger == "Line0";
		StoppedCaptureButton.IsEnabled = flag && connected;
	}

	private void LoadSettings()
	{
		JsonNode node = config["camera"];
		CameraIp.Text = Setting(node, "ip");
		Exposure.Text = Setting(node, "exposure_us");
		Gain.Text = Setting(node, "gain_db");
		ExposureDelay.Text = Setting(node, "trigger_exposure_delay_ms");
		DebugEnabled.IsChecked = config["debug_enabled"]?.GetValue<bool>();
		DataDir.Text = Setting(config, "data_dir");
		// 焊缝判据（1.1.47）：刀纹门限属于算法参数，改它不该重连相机。
		KnurlHc.Text = Setting(config["seam"], "bright_knurl_hc");
		if (string.IsNullOrWhiteSpace(KnurlHc.Text))
		{
			// 与 SeamConfig.bright_knurl_hc 保持一致（1.1.48：3.2 → 2.95）
			KnurlHc.Text = "2.95";
		}
		SyncImageSaving();
		JsonNode node2 = config["motion"];
		Omega.Text = Setting(node2, "workpiece_angular_velocity_deg_s");
		TargetAngle.Text = Setting(node2, "target_angle_deg");
		StopTolerance.Text = Setting(node2, "stop_tolerance_deg");
		Bias.Text = Setting(node2, "angle_bias_deg");
		Delay.Text = Setting(node2, "receiver_delay_ms");
		BrakeTravel.Text = Setting(node2, "brake_travel_deg");
		BrakeDuration.Text = Setting(node2, "brake_duration_ms");
		BrakeOmega.Text = Setting(node2, "brake_calibration_angular_velocity_deg_s");
		JsonNode jsonNode = config["result_tcp"];
		TcpEnabled.IsChecked = jsonNode?["enabled"]?.GetValue<bool>();
		TcpBind.Text = Setting(jsonNode, "bind");
		TcpPort.Text = Setting(jsonNode, "port");
		string text = Setting(node, "trigger_source");
		TriggerSource.SelectedValue = (string.IsNullOrEmpty(text) ? "Software" : text);
		JsonNode jsonNode2 = config["io_stop"];
		IoEnabled.IsChecked = jsonNode2?["enabled"]?.GetValue<bool>() == true;
		DriverVerified.IsChecked = jsonNode2?["driver_verified"]?.GetValue<bool>() == true;
		TimeVerified.IsChecked = jsonNode2?["timing_verified"]?.GetValue<bool>() == true;
		StopValue.Text = Setting(jsonNode2, "stop_value");
		ImageOffset.Text = Setting(jsonNode2, "exposure_offset_ms");
		StopShift.Text = Setting(jsonNode2, "stop_shift_ms");
		if (string.IsNullOrEmpty(StopShift.Text))
		{
			StopShift.Text = "0";
		}
		TriggerInterval.Text = ((jsonNode2?["trigger_min_interval_ms"]?.GetValue<double>() ?? 1000.0) / 1000.0).ToString(CultureInfo.InvariantCulture);
		string faultMode = jsonNode2?["fault_mode"]?.GetValue<string>() == "auto" ? "auto" : "manual";
		FaultMode.SelectedIndex = (faultMode == "auto") ? 1 : 0;
		FaultOutput.IsChecked = jsonNode2?["fault_output"]?.GetValue<bool>() == true;
		Footer.Text = $"采集配置：{Exposure.Text} μs / {Gain.Text} dB    |    {((SelectedTriggerSource == "Line0") ? "Line0 上升沿触发" : "软件触发")}";
		// 启动行为以注册表为准：这两项属于本机，不在运行配置里
		startupReady = false;
		AutoStart.IsChecked = LocalSettings.AutoStart;
		StartMaximized.IsChecked = LocalSettings.StartMaximized;
		startupReady = true;
		StartupStatus.Text = (LocalSettings.AutoStart ? "开机自启动已启用" : "开机自启动未启用") + (LocalSettings.StartMaximized ? "；启动时最大化" : "；启动时按原窗口尺寸");
		StartupStatus.Foreground = Brushes.LightSteelBlue;
		// 磁盘清理：来自 config.maintenance，缺项按引擎默认值显示
		JsonNode mnt = config["maintenance"];
		CleanEnabled.IsChecked = mnt?["enabled"]?.GetValue<bool>() ?? true;
		KeepDays.Text = Setting(mnt, "keep_days");
		MinFreeGb.Text = Setting(mnt, "min_free_gb");
		CheckInterval.Text = Setting(mnt, "check_interval_min");
		if (string.IsNullOrWhiteSpace(KeepDays.Text))
		{
			KeepDays.Text = "30";
		}
		if (string.IsNullOrWhiteSpace(MinFreeGb.Text))
		{
			MinFreeGb.Text = "20";
		}
		if (string.IsNullOrWhiteSpace(CheckInterval.Text))
		{
			CheckInterval.Text = "10";
		}
		RefreshControlState();
	}

	private static double? Number(string text)
	{
		if (!string.IsNullOrWhiteSpace(text))
		{
			return double.Parse(text, CultureInfo.InvariantCulture);
		}
		return null;
	}

	private void SetSaveStatus(string text, Brush color, bool inProgress)
	{
		savingSettings = inProgress;
		SaveImages.IsEnabled = !inProgress && !savingImages && !closing;
		CaptureSaveStatus.Text = text;
		MotionSaveStatus.Text = text;
		TriggerSaveStatus.Text = text;
		CaptureSaveStatus.Foreground = color;
		MotionSaveStatus.Foreground = color;
		TriggerSaveStatus.Foreground = color;
		SaveCaptureButton.IsEnabled = !inProgress;
		SaveMotionButton.IsEnabled = !inProgress;
		SaveTriggerButton.IsEnabled = !inProgress;
		SaveCaptureButton.Content = (inProgress ? "保存中…" : "保存采集参数");
		SaveMotionButton.Content = (inProgress ? "保存中…" : "保存参数");
	}

	private async void EnumerateCameras(object s, RoutedEventArgs e)
	{
		if (busy)
		{
			EnumerateStatus.Text = "检测进行中，请等本轮结束再枚举。";
			return;
		}
		EnumerateCameraButton.IsEnabled = false;
		EnumerateStatus.Text = "正在枚举相机…";
		try
		{
			await engine.Send(new { command = "enum_cameras" });
		}
		catch (Exception ex)
		{
			EnumerateCameraButton.IsEnabled = true;
			EnumerateStatus.Text = "枚举失败：" + ex.Message;
		}
	}

	private void OnCameras(JsonElement e)
	{
		EnumerateCameraButton.IsEnabled = true;
		List<CameraDevice> list = new List<CameraDevice>();
		if (e.TryGetProperty("devices", out JsonElement value) && value.ValueKind == JsonValueKind.Array)
		{
			foreach (JsonElement item in value.EnumerateArray())
			{
				list.Add(CameraDevice.From(item));
			}
		}
		if (list.Count == 0)
		{
			EnumerateStatus.Text = "没有发现相机：检查相机上电、网线是否接到同一网段、防火墙是否放行。";
			return;
		}
		CameraDevice chosen = CameraPicker.Show(this, list);
		if (chosen == null)
		{
			EnumerateStatus.Text = $"枚举到 {list.Count} 台相机，未选择。";
			return;
		}
		CameraIp.Text = chosen.Ip;
		if (config != null && config["camera"] is JsonObject camera)
		{
			camera["serial"] = chosen.Serial;
			camera["ip"] = chosen.Ip;
		}
		EnumerateStatus.Text = $"已选 {chosen.Model} · {chosen.Serial} · {chosen.Ip}；点“保存采集参数”后生效。";
	}

	private async void SaveSettings(object s, RoutedEventArgs e)
	{
		await ApplySettings(connected);
	}

	private async void SaveTriggerSettings(object s, RoutedEventArgs e)
	{
		await ApplySettings(reconnect: true);
	}

	private async Task ApplySettings(bool reconnect)
	{
		if (busy)
		{
			SetSaveStatus("暂不能保存：检测正在进行，请等待本轮结束。", Brushes.Orange, inProgress: false);
			AddLog("检测进行中，请等待本轮结束后保存参数");
			return;
		}
		try
		{
			JsonObject jsonObject = config.DeepClone().AsObject();
			JsonNode? jsonNode = jsonObject["camera"];
			jsonNode["ip"] = CameraIp.Text.Trim();
			jsonNode["exposure_us"] = Number(Exposure.Text) ?? 3000.0;
			jsonNode["gain_db"] = Number(Gain.Text).GetValueOrDefault();
			jsonNode["trigger_exposure_delay_ms"] = Number(ExposureDelay.Text);
			JsonNode? jsonNode2 = jsonObject["motion"];
			jsonNode2["workpiece_angular_velocity_deg_s"] = Number(Omega.Text);
			// 目标角不能为空（引擎要求 [0,360)）。留空表示不改，保留原值，不做默认值猜测。
			double? targetAngle = Number(TargetAngle.Text);
			if (targetAngle.HasValue)
			{
				jsonNode2["target_angle_deg"] = targetAngle.Value;
			}
			jsonNode2["stop_tolerance_deg"] = Number(StopTolerance.Text);
			jsonNode2["angle_bias_deg"] = Number(Bias.Text).GetValueOrDefault();
			jsonNode2["receiver_delay_ms"] = Number(Delay.Text);
			jsonNode2["brake_travel_deg"] = Number(BrakeTravel.Text);
			jsonNode2["brake_duration_ms"] = Number(BrakeDuration.Text);
			jsonNode2["brake_calibration_angular_velocity_deg_s"] = Number(BrakeOmega.Text);
			JsonNode? jsonNode3 = jsonObject["result_tcp"];
			jsonNode3["enabled"] = TcpEnabled.IsChecked == true;
			jsonNode3["bind"] = TcpBind.Text.Trim();
			jsonNode3["port"] = int.Parse(TcpPort.Text);
			jsonNode["trigger_source"] = SelectedTriggerSource;
			JsonObject jsonObject2 = jsonObject["io_stop"]?.AsObject();
			if (jsonObject2 == null)
			{
				jsonObject2 = (JsonObject)(jsonObject["io_stop"] = new JsonObject());
			}
			jsonObject2["enabled"] = IoEnabled.IsChecked == true;
			jsonObject2["driver_verified"] = DriverVerified.IsChecked == true;
			jsonObject2["timing_verified"] = TimeVerified.IsChecked == true;
			jsonObject2["stop_value"] = (string.IsNullOrWhiteSpace(StopValue.Text) ? null : JsonValue.Create(bool.Parse(StopValue.Text)));
			jsonObject2["exposure_offset_ms"] = Number(ImageOffset.Text);
			jsonObject2["stop_shift_ms"] = Number(StopShift.Text).GetValueOrDefault();
			jsonObject2["trigger_min_interval_ms"] = (Number(TriggerInterval.Text) ?? 1.0) * 1000.0;
			string selectedFaultMode = (FaultMode.SelectedItem as ComboBoxItem)?.Tag as string ?? "manual";
			jsonObject2["fault_mode"] = selectedFaultMode;
			jsonObject2["fault_output"] = FaultOutput.IsChecked == true;
			if (!jsonObject2.ContainsKey("fault_value"))
			{
				jsonObject2["fault_value"] = true;
			}
			if (selectedFaultMode == "auto" && FaultOutput.IsChecked != true)
			{
				SetSaveStatus("自动模式必须勾选「启用Line2故障输出」，否则PLC收不到故障信号。", Brushes.OrangeRed, inProgress: false);
				return;
			}
			reconnectingAfterSave = reconnect;
			SetSaveStatus("正在校验并保存参数…", Brushes.Gold, inProgress: true);
			await Send(new
			{
				command = "configure",
				config = jsonObject,
				reconnect = reconnect
			});
		}
		catch (Exception ex)
		{
			SetSaveStatus("保存失败：参数格式错误：" + ex.Message, Brushes.OrangeRed, inProgress: false);
			AddLog("参数格式错误：" + ex.Message);
		}
	}

	private async Task FinishTest()
	{
		if (!closing && !canClose)
		{
			Directory.CreateDirectory(Path.Combine(engine.Root, "verification"));
			string path = Path.Combine(engine.Root, "verification");
			File.WriteAllText(Path.Combine(path, "wpf_events.json"), JsonSerializer.Serialize(testEvents, new JsonSerializerOptions
			{
				WriteIndented = true
			}));
			await Task.Delay(300);
			UpdateLayout();
			RenderTargetBitmap renderTargetBitmap = new RenderTargetBitmap((int)base.ActualWidth, (int)base.ActualHeight, 96.0, 96.0, PixelFormats.Pbgra32);
			renderTargetBitmap.Render(this);
			PngBitmapEncoder pngBitmapEncoder = new PngBitmapEncoder();
			pngBitmapEncoder.Frames.Add(BitmapFrame.Create(renderTargetBitmap));
			using (FileStream stream = File.Create(Path.Combine(path, "wpf_live.png")))
			{
				pngBitmapEncoder.Save(stream);
			}
			Close();
		}
	}

	private async Task VerifyLayout()
	{
		string text = Argument("--test-output");
		if (text == null)
		{
			text = Path.Combine(engine.Root, "..", "verification", "io_control_20261013_v01", "layout_v01");
		}
		string folder = text;
		Directory.CreateDirectory(folder);
		try
		{
			config = JsonNode.Parse(File.ReadAllText(engine.ConfigPath)).AsObject();
			LoadSettings();
			State.Text = "布局验证 / 相机未连接";
			List<object> checks = new List<object>();
			(int, int)[] array = new(int, int)[3]
			{
				(1440, 940),
				(1120, 760),
				(980, 640)
			};
			for (int i = 0; i < array.Length; i++)
			{
				(int, int) size = array[i];
				base.Width = size.Item1;
				base.Height = size.Item2;
				string selectedPage = Argument("--test-page");
				for (int page = 0; page < Pages.Items.Count; page++)
				{
					if (selectedPage != null && page + 1 != int.Parse(selectedPage))
					{
						continue;
					}
					Pages.SelectedIndex = page;
					await Task.Delay(150);
					UpdateLayout();
					bool flag = true;
					if (page == 5)
					{
						Rect rect = MotionCard.TransformToAncestor(this).TransformBounds(new Rect(MotionCard.RenderSize));
						Rect rect2 = CommunicationCard.TransformToAncestor(this).TransformBounds(new Rect(CommunicationCard.RenderSize));
						flag = rect.Right + 10.0 <= rect2.Left;
						if (!flag)
						{
							throw new InvalidOperationException("角度和通信区域重叠");
						}
					}
					RenderTargetBitmap renderTargetBitmap = new RenderTargetBitmap((int)base.ActualWidth, (int)base.ActualHeight, 96.0, 96.0, PixelFormats.Pbgra32);
					renderTargetBitmap.Render(this);
					PngBitmapEncoder pngBitmapEncoder = new PngBitmapEncoder();
					pngBitmapEncoder.Frames.Add(BitmapFrame.Create(renderTargetBitmap));
					using (FileStream stream = File.Create(Path.Combine(folder, $"{size.Item1}x{size.Item2}-page{page + 1}.png")))
					{
						pngBitmapEncoder.Save(stream);
					}
					checks.Add(new
					{
						width = base.ActualWidth,
						height = base.ActualHeight,
						page = page + 1,
						separated = flag,
						iconLoaded = (base.Icon != null),
						triggerSource = SelectedTriggerSource,
						triggerEditable = TriggerSource.IsEditable
					});
				}
			}
			SetSaveStatus("正在校验并保存参数…", Brushes.Gold, inProgress: true);
			if (SaveCaptureButton.IsEnabled || SaveMotionButton.IsEnabled)
			{
				throw new InvalidOperationException("保存期间按钮未禁用");
			}
			SetSaveStatus("保存成功；参数已写入，采集前请重新连接相机。", Brushes.MediumSpringGreen, inProgress: false);
			if (!SaveCaptureButton.IsEnabled || !SaveMotionButton.IsEnabled || CaptureSaveStatus.Text != MotionSaveStatus.Text)
			{
				throw new InvalidOperationException("保存反馈状态不同步");
			}
			File.WriteAllText(Path.Combine(folder, "checks.json"), JsonSerializer.Serialize(checks, new JsonSerializerOptions
			{
				WriteIndented = true
			}));
		}
		catch (Exception ex)
		{
			File.WriteAllText(Path.Combine(folder, "failure.txt"), ex.ToString());
		}
		canClose = true;
		singleton?.Dispose();
		Close();
	}

	private void VerifyStartupSettings()
	{
		string folder = Argument("--test-output") ?? Path.Combine(engine.Root, "..", "verification");
		Directory.CreateDirectory(folder);
		bool autoBefore = LocalSettings.AutoStart;
		bool maxBefore = LocalSettings.StartMaximized;
		List<string> checks = new List<string>();
		try
		{
			LocalSettings.AutoStart = true;
			checks.Add((LocalSettings.AutoStart ? "通过" : "失败") + " 勾选后启动项可读回");
			using (RegistryKey key = Registry.CurrentUser.OpenSubKey("Software\\Microsoft\\Windows\\CurrentVersion\\Run"))
			{
				string value = key?.GetValue("CLASER.WeldVision") as string;
				bool quoted = value != null && value.StartsWith("\"") && value.EndsWith("\"");
				checks.Add((quoted ? "通过" : "失败") + " 启动项带引号：" + value);
			}
			LocalSettings.StartMaximized = false;
			checks.Add((!LocalSettings.StartMaximized ? "通过" : "失败") + " 关闭最大化可读回");
			LocalSettings.StartMaximized = true;
			checks.Add((LocalSettings.StartMaximized ? "通过" : "失败") + " 开启最大化可读回");
		}
		catch (Exception ex)
		{
			checks.Add("失败 写入异常：" + ex.Message);
		}
		finally
		{
			LocalSettings.AutoStart = autoBefore;
			LocalSettings.StartMaximized = maxBefore;
			checks.Add((LocalSettings.AutoStart == autoBefore ? "通过" : "失败") + " 启动项已还原");
			checks.Add((LocalSettings.StartMaximized == maxBefore ? "通过" : "失败") + " 最大化已还原");
		}
		File.WriteAllLines(Path.Combine(folder, "startup_test.txt"), checks);
		canClose = true;
		singleton?.Dispose();
		Close();
	}

	private async Task VerifyImageSaving()
	{
		string folder = Argument("--test-output") ?? Path.Combine(engine.Root, "verification", "save-images");
		Directory.CreateDirectory(folder);
		List<object> checks = new List<object>();
		try
		{
			_ = 18;
			try
			{
				engine.Start();
				await WaitFor(() => config.Count > 0 && SaveImages.IsEnabled);
				await Toggle(value: false);
				await Snapshot("关闭-1440", 1440, 940);
				await engine.Stop();
				config = new JsonObject();
				engine.Start();
				await WaitFor(() => config.Count > 0);
				if (SaveImages.IsChecked != false)
				{
					throw new InvalidOperationException("重启未保留关闭状态");
				}
				checks.Add(new
				{
					restartRemembersOff = true
				});
				await Toggle(value: true);
				await Snapshot("开启-1440", 1440, 940);
				string destination = Path.Combine(folder, "自选 存图路径");
				DataDir.Text = destination;
				DebugEnabled.IsChecked = false;
				SaveStorageButton.RaiseEvent(new RoutedEventArgs(ButtonBase.ClickEvent));
				await WaitFor(() => !savingStorage && config["data_dir"]?.GetValue<string>() == destination);
				if (config["debug_enabled"]?.GetValue<bool>() ?? true)
				{
					goto IL_0586;
				}
				JsonNode? jsonNode = config["save_raw"];
				if (jsonNode == null || !jsonNode.GetValue<bool>())
				{
					goto IL_0586;
				}
				if (SaveImages.IsChecked != true)
				{
					throw new InvalidOperationException("关闭中间图不应关闭总开关");
				}
				Pages.SelectedIndex = 4;
				await Snapshot("存图设置-1440", 1440, 940);
				await Snapshot("存图设置-980", 980, 640);
				checks.Add(new
				{
					storagePath = destination,
					debug = false,
					master = true
				});
				await engine.Stop();
				config = new JsonObject();
				engine.Start();
				await WaitFor(() => config.Count > 0);
				if (config["data_dir"]?.GetValue<string>() != destination || (config["debug_enabled"]?.GetValue<bool>() ?? true))
				{
					throw new InvalidOperationException("重启未保留路径和调试开关");
				}
				checks.Add(new
				{
					storageRestartPersistence = true
				});
				Pages.SelectedIndex = 0;
				string text = Argument("--test-image");
				if (text != null)
				{
					await Send(new
					{
						command = "file",
						path = text
					});
					await WaitFor(() => testEvents.Any((JsonElement v) => S(v, "event") == "archive_progress" && S(v, "status") == "SAVED"));
					await Snapshot("生产存图计数-1440", 1440, 940);
					await Snapshot("生产存图计数-980", 980, 640);
					if (testEvents.Any(delegate(JsonElement v)
					{
						switch (S(v, "event"))
						{
						case "connected":
						case "disconnected":
						case "configured":
							return true;
						default:
							return false;
						}
					}))
					{
						throw new InvalidOperationException("存图设置不应重连相机");
					}
					checks.Add(new
					{
						realServiceArchive = true,
						cameraReconnects = 0,
						counts = ArchiveCounts.Text
					});
				}
				ioActive = true;
				connected = true;
				appliedTrigger = "Line0";
				SetLiveUi(active: false);
				if (DataDir.IsEnabled || BrowseDataButton.IsEnabled || !SaveStorageButton.IsEnabled)
				{
					throw new InvalidOperationException("运行时路径应锁定，调试开关应可保存");
				}
				if (Actions.IsEnabled || !SaveImages.IsEnabled)
				{
					throw new InvalidOperationException("触发运行时存图开关被连带禁用");
				}
				await Toggle(value: false);
				checks.Add(new
				{
					ioUiAllowsToggle = true,
					realHardwareUsed = false
				});
				ImageSavingFailed("测试写入失败");
				if (SaveImages.IsChecked != false || !SaveImages.IsEnabled || ImageSaveState.Text != "切换失败")
				{
					throw new InvalidOperationException("失败未恢复原值");
				}
				checks.Add(new
				{
					failureRestoresAppliedValue = true
				});
				ioActive = false;
				connected = false;
				appliedTrigger = "";
				SetLiveUi(active: false);
				await Toggle(value: true);
				await Snapshot("开启-980", 980, 640);
				File.WriteAllText(Path.Combine(folder, "checks.json"), JsonSerializer.Serialize(checks, new JsonSerializerOptions
				{
					WriteIndented = true
				}));
				goto end_IL_00f5;
				IL_0586:
				throw new InvalidOperationException("中间图开关不应关闭原图");
				end_IL_00f5:;
			}
			catch (Exception ex)
			{
				File.WriteAllText(Path.Combine(folder, "failure.txt"), ex.ToString());
			}
		}
		finally
		{
			await engine.Stop();
			canClose = true;
			singleton?.Dispose();
			Close();
		}
		async Task Snapshot(string name, int width, int height)
		{
			base.Width = width;
			base.Height = height;
			await Task.Delay(120);
			UpdateLayout();
			if (Pages.SelectedIndex == 0)
			{
				Rect rect = SaveImages.TransformToAncestor(this).TransformBounds(new Rect(SaveImages.RenderSize));
				Rect rect2 = Actions.TransformToAncestor(this).TransformBounds(new Rect(Actions.RenderSize));
				if (rect.Right > base.ActualWidth || rect.Left < rect2.Right)
				{
					throw new InvalidOperationException("存图开关越界或覆盖按钮");
				}
			}
			RenderTargetBitmap renderTargetBitmap = new RenderTargetBitmap((int)base.ActualWidth, (int)base.ActualHeight, 96.0, 96.0, PixelFormats.Pbgra32);
			renderTargetBitmap.Render(this);
			PngBitmapEncoder pngBitmapEncoder = new PngBitmapEncoder
			{
				Frames = { BitmapFrame.Create(renderTargetBitmap) }
			};
			using FileStream stream = File.Create(Path.Combine(folder, name + ".png"));
			pngBitmapEncoder.Save(stream);
		}
		async Task Toggle(bool value)
		{
			SaveImages.IsChecked = value;
			SaveImages.RaiseEvent(new RoutedEventArgs(ButtonBase.ClickEvent));
			await WaitFor(delegate
			{
				if (!savingImages)
				{
					JsonNode? jsonNode2 = config["save_images"];
					if (jsonNode2 == null)
					{
						return false;
					}
					return jsonNode2.GetValue<bool>() == value;
				}
				return false;
			});
			if (SaveImages.IsChecked != value || !SaveImages.IsEnabled)
			{
				throw new InvalidOperationException("开关与服务状态不同步");
			}
			checks.Add(new
			{
				enabled = value,
				state = ImageSaveState.Text,
				connected = connected,
				ioActive = ioActive
			});
		}
		static async Task WaitFor(Func<bool> condition)
		{
			DateTime until = DateTime.UtcNow.AddSeconds(12.0);
			while (!condition())
			{
				if (DateTime.UtcNow > until)
				{
					throw new TimeoutException("存图状态等待超时");
				}
				await Task.Delay(40);
			}
		}
	}

	private async Task VerifyResult()
	{
		string folder = Argument("--test-output") ?? Path.GetDirectoryName(Path.GetFullPath(testResult));
		Directory.CreateDirectory(folder);
		try
		{
			config = JsonNode.Parse(File.ReadAllText(engine.ConfigPath)).AsObject();
			LoadSettings();
			JsonObject jsonObject = JsonNode.Parse(File.ReadAllText(testResult)).AsObject();
			jsonObject["event"] = "result";
			using (JsonDocument jsonDocument = JsonDocument.Parse(jsonObject.ToJsonString()))
			{
				HandleEvent(jsonDocument.RootElement.Clone());
			}
			string text = jsonObject["preview_path"]?.GetValue<string>();
			if (text != null)
			{
				using JsonDocument jsonDocument2 = JsonDocument.Parse(JsonSerializer.Serialize(new
				{
					@event = "preview",
					id = jsonObject["id"].GetValue<string>(),
					image = Convert.ToBase64String(File.ReadAllBytes(text))
				}));
				HandleEvent(jsonDocument2.RootElement.Clone());
			}
			State.Text = "归档帧显示验证 / 相机未连接";
			List<object> checks = new List<object>();
			(int, int)[] array = ((Argument("--test-formal-layout") == null) ? new(int, int)[2]
			{
				(1440, 940),
				(980, 640)
			} : new(int, int)[5]
			{
				(0, 0),
				(1920, 1080),
				(1440, 940),
				(1366, 768),
				(1120, 760)
			});
			(int, int)[] array2 = array;
			for (int i = 0; i < array2.Length; i++)
			{
				(int, int) size = array2[i];
				base.WindowState = ((size.Item1 == 0) ? WindowState.Maximized : WindowState.Normal);
				if (size.Item1 != 0)
				{
					base.Width = size.Item1;
					base.Height = size.Item2;
				}
				await Task.Delay(200);
				UpdateLayout();
				Log.ScrollToEnd();
				await Task.Delay(50);
				TextBlock[] array3 = new TextBlock[3] { Angle, WaitTime, Judge };
				foreach (TextBlock textBlock in array3)
				{
					if (new FormattedText(textBlock.Text, CultureInfo.CurrentCulture, FlowDirection.LeftToRight, new Typeface(textBlock.FontFamily, textBlock.FontStyle, textBlock.FontWeight, textBlock.FontStretch), textBlock.FontSize, textBlock.Foreground, VisualTreeHelper.GetDpi(this).PixelsPerDip).WidthIncludingTrailingWhitespace > textBlock.ActualWidth + 0.5)
					{
						throw new InvalidOperationException($"结果显示宽度不足：{textBlock.Name} / {size.Item1}");
					}
				}
				DpiScale dpi = VisualTreeHelper.GetDpi(this);
				RenderTargetBitmap renderTargetBitmap = new RenderTargetBitmap((int)Math.Ceiling(base.ActualWidth * dpi.DpiScaleX), (int)Math.Ceiling(base.ActualHeight * dpi.DpiScaleY), dpi.PixelsPerInchX, dpi.PixelsPerInchY, PixelFormats.Pbgra32);
				renderTargetBitmap.Render(this);
				PngBitmapEncoder pngBitmapEncoder = new PngBitmapEncoder();
				pngBitmapEncoder.Frames.Add(BitmapFrame.Create(renderTargetBitmap));
				string text2 = ((size.Item1 == 0) ? "正式最大化" : $"result-{size.Item1}x{size.Item2}");
				using (FileStream stream = File.Create(Path.Combine(folder, text2 + ".png")))
				{
					pngBitmapEncoder.Save(stream);
				}
				Rect rect = ResultCards.TransformToAncestor(ResultHost).TransformBounds(new Rect(ResultCards.RenderSize));
				Rect rect2 = MotionState.TransformToAncestor(ProductionPage).TransformBounds(new Rect(MotionState.RenderSize));
				Rect rect3 = Log.TransformToAncestor(ProductionPage).TransformBounds(new Rect(Log.RenderSize));
				if (rect.Top < -0.5 || rect.Bottom > ResultHost.ActualHeight + 0.5 || rect.Right > ResultHost.ActualWidth + 0.5)
				{
					throw new InvalidOperationException("右侧结果未完整显示");
				}
				if (rect2.Bottom > ProductionPage.ActualHeight + 0.5 || rect3.Bottom > ProductionPage.ActualHeight + 0.5)
				{
					throw new InvalidOperationException("底部状态或日志未完整显示");
				}
				if (Preview.ActualHeight < 140.0)
				{
					throw new InvalidOperationException("检测图像区域被压缩");
				}
				checks.Add(new
				{
					width = base.ActualWidth,
					height = base.ActualHeight,
					dpi = dpi.PixelsPerInchX,
					windowState = base.WindowState.ToString(),
					previewHeight = Preview.ActualHeight,
					resultHeight = rect.Height,
					availableHeight = ResultHost.ActualHeight,
					resultScale = rect.Width / ResultCards.ActualWidth,
					allResultsVisible = true,
					pageScroll = false,
					angle = Angle.Text,
					wait = WaitTime.Text,
					status = Judge.Text,
					angleNote = AngleNote.Text,
					waitNote = WaitNote.Text
				});
			}
			File.WriteAllText(Path.Combine(folder, "result-checks.json"), JsonSerializer.Serialize(checks, new JsonSerializerOptions
			{
				WriteIndented = true
			}));
		}
		catch (Exception ex)
		{
			File.WriteAllText(Path.Combine(folder, "failure.txt"), ex.ToString());
		}
		canClose = true;
		singleton?.Dispose();
		Close();
	}

	private async Task VerifyControlStates()
	{
		string folder = Argument("--test-output") ?? Path.Combine(engine.Root, "verification", "control_states");
		Directory.CreateDirectory(folder);
		try
		{
			JsonObject original = JsonNode.Parse(File.ReadAllText(engine.ConfigPath)).AsObject();
			List<object> checks = new List<object>();
			Pages.SelectedIndex = 1;
			List<object> toggleChecks = new List<object>();
			List<object> brakeChecks = new List<object>();
			CheckBrake("初始", "当前刹车：状态未知");
			string[] array = new string[3] { "Software", "Line0", "" };
			foreach (string source in array)
			{
				JsonObject jsonObject = original.DeepClone().AsObject();
				jsonObject["camera"]["trigger_source"] = ((source == "") ? "Software" : source);
				Replay(new
				{
					@event = "configured",
					config = jsonObject,
					reconnect_requested = (source != "")
				});
				if (source != "")
				{
					Replay(new
					{
						@event = "connected",
						trigger_source = source
					});
				}
				else
				{
					Replay(new
					{
						@event = "disconnected"
					});
				}
				Replay(new
				{
					@event = "ready"
				});
				if (CaptureButton.IsEnabled != (source == "Software") || IoStartButton.IsEnabled != (source == "Line0"))
				{
					throw new InvalidOperationException("连接/触发源与按钮状态不一致");
				}
				if (source != "" && savingSettings)
				{
					throw new InvalidOperationException("应用成功后保存状态未结束");
				}
				State.Text = "模拟状态验证 / 未连接实物";
				await Task.Delay(150);
				UpdateLayout();
				SaveVisual((source == "") ? "disconnected" : source);
				checks.Add(new
				{
					source = source,
					captureEnabled = CaptureButton.IsEnabled,
					hardwareStartEnabled = IoStartButton.IsEnabled,
					applied = AppliedTriggerState.Text,
					saveStatus = TriggerSaveStatus.Text
				});
			}
			JsonObject jsonObject2 = original.DeepClone().AsObject();
			jsonObject2["camera"]["trigger_source"] = "Line0";
			Replay(new
			{
				@event = "configured",
				config = jsonObject2,
				reconnect_requested = true
			});
			Replay(new
			{
				@event = "connected",
				trigger_source = "Line0"
			});
			Replay(new
			{
				@event = "ready"
			});
			Replay(new
			{
				@event = "io_status",
				message = "模拟Line1输出已配置 / 未连接实物"
			});
			await CheckToggle("ready", running: false, enabled: true);
			busy = true;
			SetLiveUi(active: false);
			await CheckToggle("pending", running: false, enabled: false);
			Replay(new
			{
				@event = "ready"
			});
			Replay(new
			{
				@event = "io_write_requested",
				output_node = "LineInverter",
				requested_output_value = false,
				action = "connect_run_ready"
			});
			Replay(new
			{
				@event = "io_setup",
				output_node = "LineInverter",
				previous_output_value = true,
				output_value = false,
				output_readback = false
			});
			CheckBrake("连接默认false", "当前刹车：停止刹车（false）");
			await SaveBrakeVisual("startup-false");
			Replay(new
			{
				@event = "io_write_requested",
				output_node = "LineInverter",
				requested_output_value = false,
				action = "arm_run_ready"
			});
			CheckBrake("开始等待的写入中", "当前刹车：未知（写入中）");
			Replay(new
			{
				@event = "io_write_readback",
				output_node = "LineInverter",
				previous_output_value = false,
				output_value = false,
				output_readback = false
			});
			Replay(new
			{
				@event = "io_started",
				output_enabled = true,
				message = "Line1=false已解除刹车，等待Line0上升沿；成像时间轴未核对，暂不执行定时刹车"
			});
			CheckBrake("开始等待读回false", "当前刹车：停止刹车（false）");
			await CheckToggle("running", running: true, enabled: true);
			if (Actions.IsEnabled)
			{
				throw new InvalidOperationException("运行时检测按钮未禁用");
			}
			Replay(new
			{
				@event = "io_finished",
				message = "模拟停止"
			});
			await CheckToggle("stopped", running: false, enabled: true);
			Replay(new
			{
				@event = "io_started",
				message = "模拟恢复等待"
			});
			await SaveBrakeVisual("armed-false");
			Replay(new
			{
				@event = "io_triggered",
				frame_num = 42
			});
			Replay(new
			{
				@event = "io_write_requested",
				output_node = "LineInverter",
				requested_output_value = false,
				action = "trigger_run_ready",
				frame_num = 42
			});
			CheckBrake("有效触发后的写入中", "当前刹车：未知（写入中）");
			Replay(new
			{
				@event = "io_write_readback",
				output_node = "LineInverter",
				previous_output_value = true,
				output_value = false,
				output_readback = false,
				frame_num = 42
			});
			Replay(new
			{
				@event = "io_trigger_released",
				frame_num = 42,
				message = "触发帧42已写false并读回；已解除刹车，开始测角"
			});
			CheckBrake("有效触发读回false", "当前刹车：停止刹车（false）");
			await SaveBrakeVisual("trigger-false");
			Replay(new
			{
				@event = "io_write_requested",
				output_node = "LineInverter",
				requested_output_value = true
			});
			CheckBrake("请求true尚未读回", "当前刹车：未知（写入中）");
			config["io_stop"]["stop_value"] = false;
			Replay(new
			{
				@event = "io_setup",
				output_node = "LineInverter",
				previous_output_value = false,
				output_value = true,
				output_readback = true
			});
			Replay(new
			{
				@event = "io_stopped",
				schedule_late_ms = 0.2
			});
			CheckBrake("读回true", "当前刹车：已刹车（true）");
			await SaveBrakeVisual("brake-true");
			if (!OutputState.Text.Contains("False → True") || !OutputState.Text.Contains("实际电压未测量"))
			{
				throw new InvalidOperationException("首次输出历史未显示前后软件值与未测量提示");
			}
			Replay(new
			{
				@event = "io_write_requested",
				output_node = "LineInverter",
				requested_output_value = false
			});
			CheckBrake("请求false尚未读回", "当前刹车：未知（写入中）");
			config["io_stop"]["stop_value"] = true;
			Replay(new
			{
				@event = "io_write_readback",
				output_node = "LineInverter",
				previous_output_value = true,
				output_value = false,
				output_readback = false
			});
			CheckBrake("读回false", "当前刹车：停止刹车（false）");
			await SaveBrakeVisual("brake-false");
			if (!OutputState.Text.Contains("True → False"))
			{
				throw new InvalidOperationException("后续输出历史未显示逻辑变化");
			}
			State.Text = "模拟输出日志显示 / 未连接实物";
			await Task.Delay(150);
			UpdateLayout();
			SaveVisual("simulated-output-log");
			Replay(new
			{
				@event = "io_write_failed",
				message = "模拟SDK写入失败"
			});
			CheckBrake("写入失败", "当前刹车：状态未知");
			await SaveBrakeVisual("brake-unknown");
			Replay(new
			{
				@event = "io_setup",
				output_node = "LineInverter",
				output_value = true
			});
			CheckBrake("缺少读回", "当前刹车：状态未知");
			Replay(new
			{
				@event = "io_setup",
				output_node = "LineInverter",
				output_readback = true
			});
			Replay(new
			{
				@event = "disconnected"
			});
			CheckBrake("断开清除旧值", "当前刹车：状态未知");
			Replay(new
			{
				@event = "io_finished",
				message = "模拟断开"
			});
			await CheckToggle("disconnected", running: false, enabled: false);
			File.WriteAllText(Path.Combine(folder, "checks.json"), JsonSerializer.Serialize(new
			{
				states = checks,
				brakeStates = brakeChecks,
				toggleStates = toggleChecks,
				outputLog = OutputState.Text,
				realHardwareUsed = false
			}, new JsonSerializerOptions
			{
				WriteIndented = true
			}));
			void CheckBrake(string step, string expected)
			{
				if (BrakeState.Text != expected)
				{
					throw new InvalidOperationException("刹车状态不一致：" + step + " / " + BrakeState.Text);
				}
				brakeChecks.Add(new
				{
					step = step,
					brake = BrakeState.Text
				});
			}
			async Task CheckToggle(string step, bool running, bool enabled)
			{
				if (IoToggleText.Text != (running ? "停止" : "启动") || IoToggleButton.IsEnabled != enabled)
				{
					throw new InvalidOperationException("主界面联动按钮不一致：" + step);
				}
				if (running && IoToggleText.FontWeight != FontWeights.Bold)
				{
					throw new InvalidOperationException("停止状态未切换字体");
				}
				Pages.SelectedIndex = 0;
				State.Text = "模拟联动状态 / 未连接实物";
				(int, int)[] array2 = new(int, int)[2]
				{
					(1440, 940),
					(980, 640)
				};
				for (int j = 0; j < array2.Length; j++)
				{
					(int, int) size = array2[j];
					base.Width = size.Item1;
					base.Height = size.Item2;
					await Task.Delay(150);
					UpdateLayout();
					Point point = IoToggleButton.TranslatePoint(new Point(0.0, 0.0), this);
					if (point.X < 0.0 || point.X + IoToggleButton.ActualWidth > base.ActualWidth)
					{
						throw new InvalidOperationException("主界面联动按钮超出窗口");
					}
					SaveVisual($"toggle-{step}-{size.Item1}x{size.Item2}");
				}
				toggleChecks.Add(new
				{
					step = step,
					running = running,
					enabled = enabled,
					text = IoToggleText.Text,
					font = IoToggleText.FontWeight.ToString()
				});
				Pages.SelectedIndex = 1;
			}
		}
		catch (Exception ex)
		{
			File.WriteAllText(Path.Combine(folder, "failure.txt"), ex.ToString());
		}
		canClose = true;
		singleton?.Dispose();
		Close();
		void Replay(object value)
		{
			using JsonDocument jsonDocument = JsonDocument.Parse(JsonSerializer.Serialize(value));
			HandleEvent(jsonDocument.RootElement.Clone());
		}
		async Task SaveBrakeVisual(string name)
		{
			State.Text = "模拟状态验证 / 未连接实物";
			(int, int)[] array2 = new(int, int)[2]
			{
				(1440, 940),
				(980, 640)
			};
			for (int j = 0; j < array2.Length; j++)
			{
				(int, int) size = array2[j];
				base.Width = size.Item1;
				base.Height = size.Item2;
				await Task.Delay(150);
				UpdateLayout();
				if (new FormattedText(BrakeState.Text, CultureInfo.CurrentCulture, FlowDirection.LeftToRight, new Typeface(BrakeState.FontFamily, BrakeState.FontStyle, BrakeState.FontWeight, BrakeState.FontStretch), BrakeState.FontSize, BrakeState.Foreground, VisualTreeHelper.GetDpi(this).PixelsPerDip).WidthIncludingTrailingWhitespace > BrakeState.ActualWidth + 0.5)
				{
					throw new InvalidOperationException("刹车状态文字显示不完整");
				}
				Point point = IoResetButton.TranslatePoint(new Point(0.0, 0.0), this);
				Point point2 = BrakeState.TranslatePoint(new Point(0.0, 0.0), this);
				if (point2.X < point.X + IoResetButton.ActualWidth || point2.X + BrakeState.ActualWidth > base.ActualWidth)
				{
					throw new InvalidOperationException("刹车状态未显示在复位按钮旁或超出窗口");
				}
				SaveVisual($"{name}-{size.Item1}x{size.Item2}");
			}
		}
		void SaveVisual(string name)
		{
			RenderTargetBitmap renderTargetBitmap = new RenderTargetBitmap((int)base.ActualWidth, (int)base.ActualHeight, 96.0, 96.0, PixelFormats.Pbgra32);
			renderTargetBitmap.Render(this);
			PngBitmapEncoder pngBitmapEncoder = new PngBitmapEncoder
			{
				Frames = { BitmapFrame.Create(renderTargetBitmap) }
			};
			using FileStream stream = File.Create(Path.Combine(folder, name + ".png"));
			pngBitmapEncoder.Save(stream);
		}
	}

	private async void OnClosing(object? sender, CancelEventArgs e)
	{
		if (canClose)
		{
			return;
		}
		e.Cancel = true;
		if (!closing)
		{
			closing = true;
			Actions.IsEnabled = false;
			State.Text = "正在释放相机并等待存图完成";
			try
			{
				await engine.Stop();
			}
			catch (Exception ex)
			{
				AddLog(ex.Message);
			}
			singleton?.Dispose();
			canClose = true;
			base.Dispatcher.BeginInvoke(new Action(base.Close));
		}
	}

}
