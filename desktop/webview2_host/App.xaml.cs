using System.Windows;

namespace SmmDesktop;

public partial class App : System.Windows.Application
{
    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        var window = new MainWindow(HostOptions.Parse(e.Args));
        window.Show();
    }
}
