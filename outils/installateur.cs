// Installateur de T3 Chat Saver. Tout est par utilisateur : aucun droit administrateur.
// Il contient l'appli et un petit Python, et ne télécharge rien.
//   (sans argument)      fenêtre d'installation
//   --extraire <dossier> copie seulement les fichiers, sans raccourci
//   --desinstaller       utilisé par Windows, « Applications installées »
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyTitle("Installateur de T3 Chat Saver")]
[assembly: AssemblyProduct("T3 Chat Saver")]
[assembly: AssemblyVersion("@VERSION@.0")]
[assembly: AssemblyFileVersion("@VERSION@.0")]

public static class Setup
{
    public const string Nom = "T3 Chat Saver";
    public const string Version = "@VERSION@";
    const string Cle = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\T3ChatSaver";
    const string Desinstallateur = "Desinstaller.exe";
    static readonly string Local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
    public static readonly string Dossier = Path.Combine(Local, "Programs", Nom);
    public static readonly string Donnees = Path.Combine(Local, Nom);
    static readonly Environment.SpecialFolder[] Emplacements = {
        Environment.SpecialFolder.Programs, Environment.SpecialFolder.DesktopDirectory, Environment.SpecialFolder.Startup };

    [STAThread]
    static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        string action = args.Length > 0 ? args[0] : "";
        try
        {
            if (action == "--extraire" && args.Length > 1) { Extraire(Path.GetFullPath(args[1]), null); return 0; }
            if (action == "--desinstaller") return Desinstaller();
            if (action == "--effacer") { Effacer(); return 0; }
            Application.Run(new Fenetre());
            return 0;
        }
        catch (Exception e)
        {
            if (action == "--extraire") { Console.Error.WriteLine(e); return 1; }
            MessageBox.Show(e.Message, Nom, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    // ------------------------------------------------------------ installation

    public static void Installer(bool bureau, bool demarrage, Action<int> avance)
    {
        Fermer(Dossier);
        Extraire(Dossier, avance);
        string config = Path.Combine(Dossier, "config.json");
        if (!File.Exists(config))  // les conversations vivent hors du programme : elles survivent à tout
            File.WriteAllText(config, new JavaScriptSerializer().Serialize(
                new Dictionary<string, object> { { "donnees", Donnees } }), new UTF8Encoding(false));
        string moi = Path.Combine(Dossier, Desinstallateur);
        if (!string.Equals(Application.ExecutablePath, moi, StringComparison.OrdinalIgnoreCase))
            File.Copy(Application.ExecutablePath, moi, true);
        bool[] voulus = { true, bureau, demarrage };
        for (int i = 0; i < voulus.Length; i++)
        {
            string lien = Lien(Emplacements[i]);
            if (voulus[i]) Raccourci(lien, Dossier, Emplacements[i] == Environment.SpecialFolder.Startup);
            else if (EstANous(lien)) File.Delete(lien);
        }
        using (RegistryKey k = Registry.CurrentUser.CreateSubKey(Cle))
        {
            k.SetValue("DisplayName", Nom);
            k.SetValue("DisplayVersion", Version);
            k.SetValue("Publisher", "ConejoCORP");
            k.SetValue("DisplayIcon", Path.Combine(Dossier, "icone.ico"));
            k.SetValue("InstallLocation", Dossier);
            k.SetValue("UninstallString", "\"" + moi + "\" --desinstaller");
            k.SetValue("EstimatedSize", 21000, RegistryValueKind.DWord);
            k.SetValue("NoModify", 1, RegistryValueKind.DWord);
            k.SetValue("NoRepair", 1, RegistryValueKind.DWord);
        }
    }

    public static void Lancer()
    {
        Process.Start(new ProcessStartInfo(Path.Combine(Dossier, "python", "pythonw.exe"),
            "\"" + Path.Combine(Dossier, "t3save.py") + "\"") { WorkingDirectory = Dossier, UseShellExecute = false });
    }

    public static void Extraire(string dossier, Action<int> avance)
    {
        string racine = dossier.TrimEnd('\\') + "\\";
        using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("contenu.zip"))
        using (ZipArchive z = new ZipArchive(s))
        {
            int n = 0;
            foreach (ZipArchiveEntry e in z.Entries)
            {
                string cible = Path.GetFullPath(racine + e.FullName);
                if (!cible.StartsWith(racine, StringComparison.OrdinalIgnoreCase)) throw new IOException("Fichier inattendu : " + e.FullName);
                Directory.CreateDirectory(Path.GetDirectoryName(cible));
                e.ExtractToFile(cible, true);
                if (avance != null) avance(++n * 100 / z.Entries.Count);
            }
        }
    }

    static string Lien(Environment.SpecialFolder ou)
    {
        return Path.Combine(Environment.GetFolderPath(ou), Nom + ".lnk");
    }

    public static void Raccourci(string lien, string dossier, bool reduit)
    {
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        dynamic r = shell.CreateShortcut(lien);
        r.TargetPath = Path.Combine(dossier, "python", "pythonw.exe");
        r.Arguments = "\"" + Path.Combine(dossier, "t3save.py") + "\"" + (reduit ? " --reduite" : "");
        r.WorkingDirectory = dossier;
        r.IconLocation = Path.Combine(dossier, "icone.ico");
        r.Description = "Suivre et sauvegarder les conversations de T3 Code et Claude Desktop";
        r.Save();
    }

    static bool EstANous(string lien)
    {
        if (!File.Exists(lien)) return false;
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell"));
        string cible = shell.CreateShortcut(lien).TargetPath;
        return cible.StartsWith(Dossier + "\\", StringComparison.OrdinalIgnoreCase);
    }

    // Demande à l'appli de se fermer, seulement si c'est bien celle de ce dossier, puis attend sa fin.
    public static void Fermer(string dossier)
    {
        string python = Path.Combine(dossier, "python", "pythonw.exe");
        if (!File.Exists(python)) return;
        int port = 47831;
        try
        {
            object p;
            var config = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(Path.Combine(dossier, "config.json")));
            if (config.TryGetValue("port", out p)) port = Convert.ToInt32(p);
        }
        catch (Exception) { }
        string adresse = "http://127.0.0.1:" + port;
        try
        {
            using (WebClient c = new WebClient { Encoding = Encoding.UTF8, Proxy = null })
            {
                var lecteur = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
                var etat = lecteur.Deserialize<Dictionary<string, object>>(c.DownloadString(adresse + "/api/etat"));
                object racine;
                if (etat.TryGetValue("racine", out racine) && string.Equals((string)racine, dossier, StringComparison.OrdinalIgnoreCase))
                {
                    c.Headers.Add("X-T3-Saver", "1");
                    c.UploadString(adresse + "/api/quitter", "{}");
                }
            }
        }
        catch (WebException) { }  // elle ne tourne pas
        for (int i = 0; i < 60; i++)
        {
            try { using (File.Open(python, FileMode.Open, FileAccess.ReadWrite, FileShare.None)) return; }
            catch (IOException) { Thread.Sleep(500); }
        }
        throw new IOException("T3 Chat Saver est encore ouvert. Ferme-le depuis l'icône près de l'horloge, puis recommence.");
    }

    // --------------------------------------------------------- désinstallation

    static int Desinstaller()
    {
        if (MessageBox.Show("Désinstaller T3 Chat Saver ?\n\nLes conversations déjà enregistrées sont gardées dans :\n" + Donnees,
                Nom, MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes) return 0;
        Fermer(Dossier);
        // Un programme ne peut pas effacer son propre dossier : une copie temporaire termine le travail.
        string copie = Path.Combine(Path.GetTempPath(), "T3-Chat-Saver-desinstaller-" + Guid.NewGuid().ToString("N") + ".exe");
        File.Copy(Application.ExecutablePath, copie, true);
        Process.Start(new ProcessStartInfo(copie, "--effacer") { WorkingDirectory = Path.GetTempPath(), UseShellExecute = false });
        return 0;
    }

    static void Effacer()
    {
        foreach (Environment.SpecialFolder ou in Emplacements) if (EstANous(Lien(ou))) File.Delete(Lien(ou));
        if (File.Exists(Path.Combine(Dossier, "t3save.py")))
            for (int i = 0; ; i++)
            {
                try { Directory.Delete(Dossier, true); break; }
                catch (Exception e)
                {
                    if (!(e is IOException || e is UnauthorizedAccessException) || i == 20) throw;
                    Thread.Sleep(500);
                }
            }
        Registry.CurrentUser.DeleteSubKey(Cle, false);
        MessageBox.Show("T3 Chat Saver est désinstallé.", Nom);
    }
}

public class Fenetre : Form
{
    readonly CheckBox bureau = new CheckBox(), demarrage = new CheckBox();
    readonly Button bouton = new Button();
    readonly ProgressBar barre = new ProgressBar();
    readonly Label etat = new Label();

    public Fenetre()
    {
        Color fond = Color.FromArgb(13, 14, 16), encre = Color.FromArgb(237, 239, 242), doux = Color.FromArgb(150, 155, 163);
        AutoScaleDimensions = new SizeF(96, 96);
        AutoScaleMode = AutoScaleMode.Dpi;
        Text = "Installer " + Setup.Nom;
        ClientSize = new Size(440, 316);
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = fond;
        ForeColor = encre;
        Font = new Font("Segoe UI", 9.75f);
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        var logo = new PictureBox { Bounds = new Rectangle(28, 26, 48, 48), SizeMode = PictureBoxSizeMode.Zoom };
        using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("icone.png")) logo.Image = new Bitmap(s);
        var titre = new Label { Text = Setup.Nom, Font = new Font("Segoe UI Semibold", 15f), Bounds = new Rectangle(88, 23, 320, 32) };
        var version = new Label { Text = "Version " + Setup.Version, ForeColor = doux, Bounds = new Rectangle(90, 54, 320, 22) };
        var texte = new Label { Text = "Enregistre tes conversations T3 Code et Claude Desktop sur ce PC. Tu choisis lesquelles dans l'appli.",
            ForeColor = doux, Bounds = new Rectangle(28, 92, 384, 44) };
        bureau.Text = "Raccourci sur le bureau";
        bureau.Bounds = new Rectangle(30, 144, 380, 26);
        demarrage.Text = "Lancer avec Windows, réduit près de l'horloge";
        demarrage.Bounds = new Rectangle(30, 172, 380, 26);
        bureau.Checked = demarrage.Checked = true;
        etat.ForeColor = doux;
        etat.Bounds = new Rectangle(28, 208, 384, 38);
        barre.Bounds = new Rectangle(28, 250, 384, 6);
        barre.Visible = false;
        bouton.Text = "Installer";
        bouton.Bounds = new Rectangle(28, 264, 384, 36);
        bouton.FlatStyle = FlatStyle.Flat;
        bouton.FlatAppearance.BorderSize = 0;
        bouton.BackColor = Color.FromArgb(241, 243, 247);
        bouton.ForeColor = fond;
        bouton.Font = new Font("Segoe UI Semibold", 9.75f);
        bouton.Click += delegate { Installer(); };
        AcceptButton = bouton;
        Controls.AddRange(new Control[] { logo, titre, version, texte, bureau, demarrage, etat, barre, bouton });
    }

    void Installer()
    {
        bool b = bureau.Checked, d = demarrage.Checked;
        bouton.Enabled = bureau.Enabled = demarrage.Enabled = false;
        barre.Visible = true;
        etat.Text = "Installation…";
        var fil = new Thread(delegate()
        {
            try
            {
                Setup.Installer(b, d, delegate(int p) { BeginInvoke((Action)delegate { barre.Value = p; }); });
                Setup.Lancer();
                BeginInvoke((Action)Close);
            }
            catch (Exception e)
            {
                BeginInvoke((Action)delegate
                {
                    etat.Text = e.Message;
                    barre.Visible = false;
                    bouton.Enabled = bureau.Enabled = demarrage.Enabled = true;
                    bouton.Text = "Réessayer";
                });
            }
        });
        fil.SetApartmentState(ApartmentState.STA);  // pour créer les raccourcis
        fil.IsBackground = true;
        fil.Start();
    }
}
