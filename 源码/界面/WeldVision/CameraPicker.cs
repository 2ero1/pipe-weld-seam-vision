using System;
using System.Collections.Generic;
using System.Text.Json;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Media;

namespace WeldVision;

/// <summary>枚举结果里的一台相机。</summary>
internal sealed class CameraDevice
{
    public string Model { get; init; } = "";
    public string Serial { get; init; } = "";
    public string Ip { get; init; } = "";
    public string Mac { get; init; } = "";

    public static CameraDevice From(JsonElement e) => new CameraDevice
    {
        Model = Text(e, "model"),
        Serial = Text(e, "serial"),
        Ip = Text(e, "ip"),
        Mac = Text(e, "mac"),
    };

    private static string Text(JsonElement e, string name) =>
        e.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";
}

/// <summary>选择相机：与本软件同一套深色样式，只挑一台，返回选中的设备。</summary>
internal static class CameraPicker
{
    private static readonly Brush Canvas = new SolidColorBrush(Color.FromRgb(0x15, 0x1D, 0x29));
    private static readonly Brush Panel = new SolidColorBrush(Color.FromRgb(0x0F, 0x17, 0x23));
    private static readonly Brush Ink = new SolidColorBrush(Color.FromRgb(0xE9, 0xEE, 0xF6));
    private static readonly Brush Muted = new SolidColorBrush(Color.FromRgb(0x9E, 0xB0, 0xC6));

    public static CameraDevice? Show(Window owner, IReadOnlyList<CameraDevice> devices)
    {
        CameraDevice? picked = null;
        var window = new Window
        {
            Title = "选择相机",
            Owner = owner,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Width = 780,
            Height = 400,
            MinWidth = 640,
            MinHeight = 360,
            Background = Canvas,
            Foreground = Ink,
            FontFamily = new FontFamily("Microsoft YaHei UI"),
            FontSize = 14,
            ShowInTaskbar = false,
        };

        var root = new Grid { Margin = new Thickness(18) };
        root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
        root.RowDefinitions.Add(new RowDefinition());
        root.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });

        var hint = new TextBlock
        {
            Text = $"枚举到 {devices.Count} 台相机。选中现场这台后点“使用这台相机”，相机会按序列号锁定，之后换网段也不用改配置。",
            Foreground = Muted,
            TextWrapping = TextWrapping.Wrap,
            Margin = new Thickness(0, 0, 0, 10),
        };
        Grid.SetRow(hint, 0);
        root.Children.Add(hint);

        var list = new ListView
        {
            Background = Panel,
            Foreground = Ink,
            BorderThickness = new Thickness(1),
            BorderBrush = new SolidColorBrush(Color.FromRgb(0x2A, 0x3A, 0x50)),
        };
        var view = new GridView();
        foreach (var (header, path, width) in new[]
                 {
                     ("型号", "Model", 220.0), ("序列号", "Serial", 170.0),
                     ("IP", "Ip", 130.0), ("MAC", "Mac", 150.0),
                 })
        {
            view.Columns.Add(new GridViewColumn
            {
                Header = header,
                Width = width,
                DisplayMemberBinding = new Binding(path),
            });
        }
        list.View = view;

        var itemStyle = new Style(typeof(ListViewItem));
        itemStyle.Setters.Add(new Setter(Control.BackgroundProperty, Brushes.Transparent));
        itemStyle.Setters.Add(new Setter(Control.ForegroundProperty, Ink));
        itemStyle.Setters.Add(new Setter(Control.PaddingProperty, new Thickness(2, 0, 2, 0)));
        var selected = new Trigger { Property = ListViewItem.IsSelectedProperty, Value = true };
        selected.Setters.Add(new Setter(Control.BackgroundProperty, new SolidColorBrush(Color.FromRgb(0x24, 0x3B, 0x56))));
        selected.Setters.Add(new Setter(Control.ForegroundProperty, Brushes.White));
        itemStyle.Triggers.Add(selected);
        var hovered = new Trigger { Property = UIElement.IsMouseOverProperty, Value = true };
        hovered.Setters.Add(new Setter(Control.BackgroundProperty, new SolidColorBrush(Color.FromRgb(0x1B, 0x2A, 0x3C))));
        itemStyle.Triggers.Add(hovered);
        list.ItemContainerStyle = itemStyle;

        var headerStyle = new Style(typeof(GridViewColumnHeader));
        headerStyle.Setters.Add(new Setter(Control.BackgroundProperty, new SolidColorBrush(Color.FromRgb(0x1B, 0x2A, 0x3C))));
        headerStyle.Setters.Add(new Setter(Control.ForegroundProperty, Muted));
        headerStyle.Setters.Add(new Setter(Control.PaddingProperty, new Thickness(8, 6, 8, 6)));
        headerStyle.Setters.Add(new Setter(Control.BorderThicknessProperty, new Thickness(0, 0, 1, 1)));
        headerStyle.Setters.Add(new Setter(Control.BorderBrushProperty, new SolidColorBrush(Color.FromRgb(0x2A, 0x3A, 0x50))));
        view.ColumnHeaderContainerStyle = headerStyle;
        foreach (var device in devices)
        {
            list.Items.Add(device);
        }
        if (list.Items.Count > 0)
        {
            list.SelectedIndex = 0;
        }
        Grid.SetRow(list, 1);
        root.Children.Add(list);

        var bar = new DockPanel { Margin = new Thickness(0, 14, 0, 0), LastChildFill = false };
        var use = new Button { Content = "使用这台相机", IsDefault = true };
        var cancel = new Button { Content = "取消", IsCancel = true };
        DockPanel.SetDock(use, Dock.Left);
        bar.Children.Add(use);
        bar.Children.Add(cancel);
        Grid.SetRow(bar, 2);
        root.Children.Add(bar);

        void Take()
        {
            if (list.SelectedItem is not CameraDevice device)
            {
                return;
            }
            picked = device;
            window.DialogResult = true;
        }

        use.Click += (_, _) => Take();
        list.MouseDoubleClick += (_, _) => Take();
        window.Content = root;
        window.ShowDialog();
        return picked;
    }
}
