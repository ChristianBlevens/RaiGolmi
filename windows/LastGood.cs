// The last launcher that worked, RaiGolmi.last.exe beside RaiGolmi.exe, and what the keeper's door
// does with it.
//
// A launcher that cannot run cannot repair itself, so the door's scheduled task runs this copy
// (Settings.ApplyKeeperDoor). It starts RaiGolmi.exe, never the machine itself, and when that one
// does not take hold, or keeps ending, it puts itself in its place. An upgrade keeps the launcher it
// replaces as the copy (common.ps1 Replace-Launcher) and goes back to it itself while the new one is
// on trial (Undo-Upgrade); the door is for after that, and for a setup that was cut off.
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading;

sealed class LastGood
{
    // How the door starts the launcher, and what follows it when the door took a start request.
    public const string ByDoor = "--by-door", TookStart = "start";
    public const string Name = "RaiGolmi";
    const string LastName = Name + ".last";

    // Starts by the door this close together mean a launcher that takes hold and then ends. The
    // door comes every five minutes, so it is put back within half an hour. Those before Windows last
    // started are not counted: the restart ended them, not the launcher.
    const int MostStarts = 3;
    static readonly TimeSpan StartsWithin = TimeSpan.FromMinutes(30);
    // From its start until it writes launcher.json, which it does once its window shows and when it
    // cannot start the machine. Long, because at a sign-in everything else on the PC starts too.
    public TimeSpan HoldWithin = TimeSpan.FromMinutes(5);

    public readonly string Exe, Last;
    // Why the launcher was put back, there until the machine has been told (Window.TendGuest).
    public readonly string PutBackFile;
    readonly string failed, starts, launcherJson;
    readonly Action<string> note;

    public LastGood(string folder, string state, string launcherJson, Action<string> note)
    {
        Exe = Path.Combine(folder, Name + ".exe");
        Last = Path.Combine(folder, LastName + ".exe");
        failed = Path.Combine(folder, Name + ".failed.exe");
        starts = Path.Combine(state, "door-starts.txt");
        PutBackFile = Path.Combine(state, "launcher-put-back.txt");
        this.launcherJson = launcherJson;
        this.note = note;
    }

    // Whether this process is the copy.
    public static bool IsThis()
    {
        return Path.GetFileNameWithoutExtension(Environment.ProcessPath) == LastName;
    }

    // A machine no upgrade has left a copy on keeps the launcher it runs.
    public void Keep()
    {
        if (!File.Exists(Last))
            CopyWhole(Exe, Last);
    }

    // RaiGolmi.exe started, or the copy put in its place and started when it fails. Called with no
    // launcher running and none held off.
    public void Start(bool tookStart)
    {
        string why = Ended();
        if (why == null || !CanPutBack())
            why = Run(tookStart);
        if (why == null)
            return;
        note("door: the launcher failed: " + why);
        if (!CanPutBack())
        {
            note("door: there is no other launcher to put back");
            return;
        }
        PutBack(why);
        why = Run(tookStart);
        if (why != null)
            note("door: the launcher put back failed too: " + why);
    }

    // Why RaiGolmi.exe is not to be started again, from what is on the disk, or null.
    string Ended()
    {
        if (!File.Exists(Exe))
            return Exe + " is not there";
        int lately = Starts().Length;
        return lately < MostStarts ? null : "it was started " + lately + " times within " +
               StartsWithin.TotalMinutes + " minutes and ended each time";
    }

    string[] Starts()
    {
        if (!File.Exists(starts))
            return Array.Empty<string>();
        DateTime now = DateTime.UtcNow, windows = now - TimeSpan.FromMilliseconds(Environment.TickCount64);
        DateTime since = now - StartsWithin > windows ? now - StartsWithin : windows;
        return File.ReadAllLines(starts).Where(line =>
            DateTime.TryParseExact(line, "o", CultureInfo.InvariantCulture, DateTimeStyles.RoundtripKind,
                                   out DateTime at) && at > since).ToArray();
    }

    bool CanPutBack()
    {
        return File.Exists(Last) &&
               !(File.Exists(Exe) && File.ReadAllBytes(Exe).AsSpan().SequenceEqual(File.ReadAllBytes(Last)));
    }

    // Why it did not take hold, or null once it has said how the machine is. One that ends well
    // before that found another launcher running.
    string Run(bool tookStart)
    {
        File.WriteAllLines(starts, Starts().Append(DateTime.UtcNow.ToString("o", CultureInfo.InvariantCulture)));
        Process p;
        try
        {
            p = Process.Start(new ProcessStartInfo(Exe, ByDoor + (tookStart ? " " + TookStart : ""))
                              { UseShellExecute = false, WorkingDirectory = Path.GetDirectoryName(Exe) });
        }
        catch (Win32Exception e)
        {
            return "Windows could not start it: " + e.Message;
        }
        using (p)
        {
            DateTime deadline = DateTime.UtcNow + HoldWithin;
            while (DateTime.UtcNow < deadline)
            {
                bool ended = p.HasExited;
                if (WroteState(p.Id) || (ended && p.ExitCode == 0))
                    return null;
                if (ended)
                    return "it ended with code " + p.ExitCode + " before it said how the machine is";
                Thread.Sleep(500);
            }
            p.Kill();
            p.WaitForExit();
            return "it said nothing of the machine within " + HoldWithin.TotalSeconds + " seconds";
        }
    }

    bool WroteState(int pid)
    {
        if (!File.Exists(launcherJson))
            return false;
        try
        {
            using (var doc = JsonDocument.Parse(File.ReadAllText(launcherJson)))
                return doc.RootElement.GetProperty("pid").GetInt32() == pid;
        }
        catch (IOException)
        {
            return false;     // it is being replaced this moment
        }
    }

    // The failed one is kept beside it for whoever looks into it. A process of it that hangs
    // without the machine would hold the file, so it goes first.
    void PutBack(string why)
    {
        foreach (Process p in Process.GetProcessesByName(Name))
            using (p)
            {
                p.Kill();
                p.WaitForExit();
            }
        if (File.Exists(Exe))
            CopyWhole(Exe, failed);
        CopyWhole(Last, Exe);
        File.Delete(starts);
        File.WriteAllText(PutBackFile, why);
        note("door: the last launcher that worked is put back; the one that failed is " + failed);
    }

    static void CopyWhole(string from, string to)
    {
        string partial = to + ".partial";
        File.Copy(from, partial, true);
        File.Move(partial, to, true);
    }
}
