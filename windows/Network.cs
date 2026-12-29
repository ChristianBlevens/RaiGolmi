// The PC's own network, watched from Windows, where alone it can be seen: the machine and the
// keeper each meet a PC that lost it as names that are not found, and neither can say why.
//
// Every Every the API is asked for its front page, which any answer but a 5xx shows to be
// reached. Out twice in a row, the log says so with what still answers (Checks) and each adapter
// as Windows has it (Adapters); an adapter that changes is logged as it does. While it lasts,
// what a user without administrator rights can run is run: each Wi-Fi adapter that is disconnected
// is asked to connect again every ReconnectEvery, as Windows does not always once an adapter's
// driver dropped it, and then Remedies. A second adapter is asked while the first still says it is
// up, since a dead one can. Restarting an adapter needs those rights, which this program does not
// have. When it is over the log says how long it was, and what Windows logged of it is kept for
// the keeper (KeepEvents).
using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Threading;
using System.Threading.Tasks;

static class NetworkWatch
{
    static readonly TimeSpan Every = TimeSpan.FromSeconds(30);
    static readonly TimeSpan Answer = TimeSpan.FromSeconds(10);
    const string Api = "api.anthropic.com";
    // Cloudflare's resolver: an address that answers on 443 with no name looked up.
    const string Outside = "1.1.1.1";

    // Minutes into an outage, and what is run then; the last again every RemedyAgain after it.
    static readonly (int Minutes, string Arguments)[] Remedies = { (5, "/flushdns"), (10, "/renew") };
    static readonly TimeSpan RemedyAgain = TimeSpan.FromMinutes(30);

    // How often Wi-Fi still disconnected is asked to connect: well past what one attempt takes.
    static readonly TimeSpan ReconnectEvery = TimeSpan.FromMinutes(2);

    static string adapters;
    static readonly object adaptersLock = new object();

    // `events`, whether Windows' own logs are kept, asked each time: the keeper is who reads them.
    public static void Start(Action<string> note, Func<bool> events)
    {
        new Thread(() => Run(note, events)) { IsBackground = true, Name = "network" }.Start();
    }

    static void Run(Action<string> note, Func<bool> events)
    {
        NetworkChange.NetworkAddressChanged += delegate { Changed(note); };
        Changed(note);
        // At the start too: an outage that ended with Windows left its reasons there.
        if (events())
            KeepEvents(note);
        DateTime? since = null;
        DateTime remedied = DateTime.MinValue;
        int remedy = 0;
        bool said = false;
        // The Wi-Fi network joined while the API was last reached; null on a cable.
        string wifi = null;
        bool wifiRead = false;
        DateTime reconnected = DateTime.MinValue;
        while (true)
        {
            try
            {
                string error = Probe();
                DateTime now = DateTime.UtcNow;
                if (error == null)
                {
                    if (said)
                    {
                        note("network: the API is reached again, after " +
                             Math.Round((now - since.Value).TotalMinutes, 1) + " minutes");
                        if (events())
                            KeepEvents(note);
                    }
                    since = null;
                    said = false;
                    remedy = 0;
                    if (!wifiRead)
                        wifi = Joined();
                    wifiRead = true;
                }
                else if (since == null)
                    since = now;
                else
                {
                    if (!said)
                        note("network: the API cannot be reached from Windows: " + error + "; " + Checks() +
                             "; adapters: " + Adapters());
                    said = true;
                    wifiRead = false;
                    string[] down = wifi == null ? new string[0] : WifiDown();
                    if (down.Length > 0 && now - reconnected >= ReconnectEvery)
                    {
                        reconnected = now;
                        // At once: one whose driver is stuck holds netsh until it is ended.
                        Task.WaitAll(down.Select(adapter => Task.Run(() =>
                            note("network: " + adapter + " is disconnected; " +
                                 Remedy("netsh", "wlan connect name=\"" + wifi + "\" interface=\"" + adapter + "\"")))).ToArray());
                    }
                    bool due = remedy < Remedies.Length ? now - since >= TimeSpan.FromMinutes(Remedies[remedy].Minutes)
                                                        : now - remedied >= RemedyAgain;
                    if (due)
                    {
                        note("network: still out; " + Checks());
                        note("network: " + Remedy("ipconfig", Remedies[Math.Min(remedy, Remedies.Length - 1)].Arguments));
                        remedy++;
                        remedied = now;
                    }
                }
            }
            // Any: one that got out of this thread would end the program, and the machine with it.
            catch (Exception e)
            {
                note("network: the check failed: " + e);
            }
            Thread.Sleep(Every);
        }
    }

    // Why the API does not answer Windows, or null when it does. A client each time, so no
    // connection kept from before an outage answers for it.
    static string Probe()
    {
        try
        {
            using (var client = new HttpClient { Timeout = Answer })
            using (var request = new HttpRequestMessage(HttpMethod.Head, "https://" + Api + "/"))
            using (var answer = client.Send(request))
                return (int)answer.StatusCode < 500 ? null : "it answered " + (int)answer.StatusCode;
        }
        catch (Exception e) when (e is HttpRequestException || e is OperationCanceledException)
        {
            return e.Message;
        }
    }

    // What still answers, from the nearest outward.
    static string Checks()
    {
        return "router: " + Router() + "; name lookup: " + Try(() => Dns.GetHostAddresses(Api)) +
               "; " + Outside + ": " + Try(() =>
               {
                   using (var tcp = new TcpClient())
                       if (!tcp.ConnectAsync(Outside, 443).Wait(Answer))
                           throw new TimeoutException("timed out");
               });
    }

    static string Router()
    {
        var routers = NetworkInterface.GetAllNetworkInterfaces()
            .Where(n => n.OperationalStatus == OperationalStatus.Up)
            .SelectMany(n => n.GetIPProperties().GatewayAddresses.Select(g => g.Address))
            .Where(a => a.AddressFamily == AddressFamily.InterNetwork && !a.Equals(IPAddress.Any))
            .Distinct().ToList();
        return routers.Count == 0 ? "none is set" : string.Join(", ", routers.Select(router => router + " " + Try(() =>
        {
            using (var ping = new Ping())
            {
                IPStatus status = ping.Send(router, 2000).Status;
                if (status != IPStatus.Success)
                    throw new TimeoutException(status.ToString());
            }
        })));
    }

    static string Try(Action ask)
    {
        try
        {
            ask();
            return "answers";
        }
        catch (Exception e) when (e is SocketException || e is PingException || e is TimeoutException ||
                                  e is AggregateException)
        {
            return "no answer (" + e.GetBaseException().Message + ")";
        }
    }

    // Each adapter but the loopback: its kind, whether it is up, its addresses, router and DNS.
    static string Adapters()
    {
        return string.Join(" | ", NetworkInterface.GetAllNetworkInterfaces()
            .Where(n => n.NetworkInterfaceType != NetworkInterfaceType.Loopback)
            .Select(n =>
            {
                IPInterfaceProperties ip = n.GetIPProperties();
                return n.Name + " (" + n.Description + ", " + n.NetworkInterfaceType + ") " + n.OperationalStatus +
                       (n.OperationalStatus != OperationalStatus.Up ? "" :
                        " " + string.Join(",", ip.UnicastAddresses.Select(a => a.Address)
                                                 .Where(a => a.AddressFamily == AddressFamily.InterNetwork)) +
                        " router " + string.Join(",", ip.GatewayAddresses.Select(g => g.Address)) +
                        " dns " + string.Join(",", ip.DnsAddresses));
            }));
    }

    static void Changed(Action<string> note)
    {
        lock (adaptersLock)
        {
            string now;
            try
            {
                now = Adapters();
            }
            catch (NetworkInformationException e)
            {
                now = "could not be read: " + e.Message;     // one going away as it is read
            }
            if (now == adapters)
                return;
            adapters = now;
            note("network: adapters: " + now);
        }
    }

    // The Wi-Fi adapters that are not connected, by name. Windows' own virtual ones, for Wi-Fi Direct,
    // have a `*` in theirs, which no adapter can be given.
    static string[] WifiDown()
    {
        return NetworkInterface.GetAllNetworkInterfaces()
            .Where(n => n.NetworkInterfaceType == NetworkInterfaceType.Wireless80211 && !n.Name.Contains('*') &&
                        n.OperationalStatus != OperationalStatus.Up)
            .Select(n => n.Name).ToArray();
    }

    // The Wi-Fi network this PC is on, or null. netsh words its lines in Windows' language, all but
    // SSID; the profile Windows saves for a network is named as the network is.
    static string Joined()
    {
        using (Process p = Process.Start(Keeper.Captured("netsh", "wlan show interfaces")))
        {
            string said = p.StandardOutput.ReadToEnd();
            p.WaitForExit();
            var ssid = System.Text.RegularExpressions.Regex.Match(said, @"(?m)^\s*SSID\s*:\s*([^\r\n""]+?)\s*$");
            return ssid.Success ? ssid.Groups[1].Value : null;
        }
    }

    static string Remedy(string program, string arguments)
    {
        try
        {
            var (code, said) = Keeper.Run(Keeper.Captured(program, arguments), TimeSpan.FromMinutes(2));
            return program + " " + arguments + " " + Keeper.Ended(code) + ": " + said;
        }
        catch (System.ComponentModel.Win32Exception e)
        {
            return program + " " + arguments + " could not be run: " + e.Message;
        }
    }

    // The last two days of the logs that say why a network went, newest first, over the last
    // ones kept: the System log has the adapters' drivers, sleep and power; the others Wi-Fi's
    // connections and each network joined and left.
    static void KeepEvents(Action<string> note)
    {
        string kept = Path.Combine(Keeper.Outbox, "windows-events");
        try
        {
            Directory.CreateDirectory(kept);
            foreach (string log in new[] { "System", "Microsoft-Windows-WLAN-AutoConfig/Operational",
                                           "Microsoft-Windows-NetworkProfile/Operational" })
            {
                ProcessStartInfo info = Keeper.Captured("wevtutil", "qe " + log + " /rd:true /c:3000 /f:text " +
                    "\"/q:*[System[TimeCreated[timediff(@SystemTime) <= 172800000]]]\"");
                using (Process p = Process.Start(info))
                using (var file = File.Create(Path.Combine(kept, log.Replace('/', '-') + ".log")))
                {
                    var refused = p.StandardError.ReadToEndAsync();
                    p.StandardOutput.BaseStream.CopyTo(file);
                    p.WaitForExit();
                    if (p.ExitCode != 0)
                        note("network: Windows' log " + log + " could not be read: " + refused.Result.Trim());
                }
            }
            note("network: Windows' own logs of the last two days are kept in " + kept);
        }
        catch (Exception e) when (e is IOException || e is UnauthorizedAccessException ||
                                  e is System.ComponentModel.Win32Exception)
        {
            note("network: Windows' own logs could not be kept: " + e.Message);
        }
    }
}
