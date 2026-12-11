// Prototype native entry for ordinary Windows 11 accounts. Built on a Windows
// runner against the in-box .NET Framework, not compiled on the user's PC.
// It never loads PowerShell or changes script policy. InstallStorage is compiled
// from the existing install.ps1 C# storage owner by windows_bootstrap_native.py.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Management;
using System.Net;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using System.Drawing;

// The in-box compiler otherwise emits an un-targeted entry that opts into
// legacy .NET networking compatibility (SSL3/TLS1.0), even on .NET 4.8 hosts.
// Retarget this process, not machine policy; OS TLS and certificate checks own
// the actual connection. Do not pin older protocols or bypass validation.
[assembly:System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]

namespace UnifiedBootstrap {
    // A stop that the person can act on: one plain cause and one next step.
    internal sealed class SetupStop : Exception {
        internal readonly string Next;
        internal SetupStop(string cause, string next) : base(cause) { Next=next; }
    }
    internal static class NativeInstaller {
        static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength=1048576, RecursionLimit=16 };
        static InstallStorage Storage;
        static string Stage="arguments";
        // The consumer installation's one folder: %LOCALAPPDATA%\Amplifier. The
        // app repeats this path inside its own data paths, and Windows refuses
        // paths of 260 characters or more unless long paths are enabled. Keep the
        // name short. docs/design/native-windows-installation.md owns the limit.
        internal const string RootName="Amplifier";
        internal const int MaxRootLength=59;
        // The source store of a new installation. Python imports module source
        // from it by ordinary paths. The name is one character: with the earlier
        // name the deepest default module does not fit at MaxRootLength. An
        // installation that has the earlier folder keeps its store there
        // (source_store in amplifier_web/windows_consumer.py).
        internal const string SourceStore="s", EarlierSourceStore="source-store";
        internal const string Started="unified-setup-started.json", Complete="unified-setup-complete.json";
        // Uninstall's own names (amplifier_web/windows_uninstall.py): the journal
        // that an uninstall with the delete choice writes before its first
        // deletion, and the entries that hold the person's data. Setup only
        // looks at them: to choose a text, and to start no launcher when its
        // look finds an entry with the journal's name. It never writes or
        // deletes them.
        internal const string Journal="unified-uninstall.json";
        internal static readonly string[] Data={"shared","app","capture","ownership","import","workspace","export"};
        internal static string Diagnostics;
        static string FailedStage, Aftermath="Setup changed nothing on this PC.";
        static bool Installed;
        static string LogPath;
        static int ChildSequence;
        static string ChildPrefix="child-";
        static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);

        static void Need(bool value, string message) { if (!value) throw new InvalidDataException(message); }
        static string Text(Dictionary<string,object> map, string key) {
            object value; Need(map.TryGetValue(key, out value) && value is string, "Missing text field: " + key);
            return (string)value;
        }
        static Dictionary<string,object> Object(Dictionary<string,object> map, string key) {
            object value; Need(map.TryGetValue(key, out value) && value is Dictionary<string,object>, "Missing object field: " + key);
            return (Dictionary<string,object>)value;
        }
        static bool OfficialAsset(string value, string suffix) {
            Uri uri;
            return Uri.TryCreate(value, UriKind.Absolute, out uri) && uri.Scheme=="https" && uri.Host=="github.com" &&
                uri.Port==443 && uri.UserInfo=="" && uri.Query=="" && uri.Fragment=="" &&
                Regex.IsMatch(uri.AbsolutePath, @"^/microsoft/amplifier-unified/releases/download/[^/]+/[^/]+" + Regex.Escape(suffix) + "$", RegexOptions.CultureInvariant) &&
                !uri.AbsolutePath.Contains("/download/latest/") && !uri.AbsolutePath.Contains("/download/main/");
        }
        internal static Dictionary<string,object> Plan(string raw) {
            Need(Utf8.GetByteCount(raw)<=1048576, "Prototype plan exceeds limit.");
            var plan=Json.Deserialize<Dictionary<string,object>>(raw);
            Need(plan!=null && plan.ContainsKey("schemaVersion") && plan["schemaVersion"] is int && (int)plan["schemaVersion"]==1,
                "Invalid prototype schema.");
            Need(Text(plan,"status")=="prototype" && Text(plan,"architecture")=="x86_64" &&
                Text(plan,"sourceMode")=="pinned-vcs" && Text(plan,"source")==NativePins.Source &&
                Text(plan,"version")==NativePins.Version && Regex.IsMatch(Text(plan,"python"), @"^3\.13\.[0-9]+$"),
                "Prototype plan is not the reviewed native candidate.");
            var capsule=Object(plan,"capsule");
            Need(OfficialAsset(Text(capsule,"url"), ".zip") && Regex.IsMatch(Text(capsule,"sha256"), "^[0-9a-f]{64}$"),
                "Prototype capsule requires an exact official HTTPS asset and digest.");
            return plan;
        }
        internal static string Quote(string value) {
            return "\"" + Regex.Replace(Regex.Replace(value, "(\\\\*)\"", "$1$1\\\""), "(\\\\+)$", "$1$1") + "\"";
        }
        static string Hash(string path) {
            using(var file=new FileStream(path,FileMode.Open,FileAccess.Read,FileShare.Read))
            using(var sha=SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "").ToLowerInvariant();
        }
        static void CheckHash(string path, string expected) { Need(Hash(path)==expected, "Artifact SHA-256 mismatch."); }
        static void PrivateText(string path, string value, bool append=false) {
            using(var stream=append?Storage.OpenAppend(path):Storage.CreateFile(path)) {
                var bytes=Utf8.GetBytes(value); stream.Write(bytes,0,bytes.Length); stream.Flush(true);
            }
            if(!append) Storage.HoldFile(path,path==LogPath);
        }
        static void Log(string value) { PrivateText(LogPath,Stage+": "+value+"\r\n",true); }
        static void CopyOrDownload(string source, string target, long maximum) {
            Storage.AssertOwnedPath(target);
            var temporary=target+".partial";
            using(var output=Storage.CreateFile(temporary)) {
                if(Uri.IsWellFormedUriString(source, UriKind.Absolute) && new Uri(source).Scheme=="https") {
                    for(int attempt=1;;attempt++) {
                        try { Download(source,output,maximum); break; }
                        catch(Exception error) {
                            // A dropped connection is ordinary: empty the same private
                            // file and try again. A refused artifact is not retried.
                            if(attempt==3 || !(error is WebException || error is IOException)) throw;
                            Log("download attempt "+attempt.ToString(CultureInfo.InvariantCulture)+" did not finish");
                            output.SetLength(0); output.Position=0;
                            System.Threading.Thread.Sleep(2000*attempt);
                        }
                    }
                } else {
                    Need(Path.IsPathRooted(source) && File.Exists(source) && (File.GetAttributes(source)&FileAttributes.ReparsePoint)==0,
                        "Local prototype input must be an ordinary absolute file.");
                    using(var input=new FileStream(source,FileMode.Open,FileAccess.Read,FileShare.Read)) CopyBounded(input,output,maximum);
                }
                output.Flush(true);
            }
            Storage.PublishFile(temporary,target); Storage.HoldFile(target,false);
        }
        static void CopyBounded(Stream input, Stream output, long maximum) {
            var buffer=new byte[65536]; long total=0; int count;
            while((count=input.Read(buffer,0,buffer.Length))>0) {
                total=checked(total+count); Need(total<=maximum,"Artifact size limit exceeded."); output.Write(buffer,0,count);
            }
        }
        static void Download(string source, Stream output, long maximum) {
            var current=new Uri(source);
            for(int n=0;n<6;n++) {
                Need(current.Scheme=="https" && current.UserInfo=="" && current.Port==443,"Unsafe artifact redirect.");
                var request=(HttpWebRequest)WebRequest.Create(current);
                request.AllowAutoRedirect=false; request.UseDefaultCredentials=false; request.Credentials=null;
                request.Timeout=30000; request.ReadWriteTimeout=30000; request.UserAgent="Amplifier-Unified-Native-Prototype";
                using(var response=(HttpWebResponse)request.GetResponse()) {
                    int code=(int)response.StatusCode;
                    if(code==301 || code==302 || code==303 || code==307 || code==308) {
                        Need(n<5 && !String.IsNullOrEmpty(response.Headers["Location"]),"Artifact redirect limit.");
                        current=new Uri(current,response.Headers["Location"]); continue;
                    }
                    Need(code==200 && response.ContentLength<=maximum,"Artifact response refused.");
                    using(var input=response.GetResponseStream()) CopyBounded(input,output,maximum);
                    return;
                }
            }
            throw new IOException("Artifact redirect limit.");
        }
        static void Extract(string archive, string destination, int entryLimit=4096, long expandedLimit=536870912,
                            bool completeHost=false) {
            ArchiveContents(archive,destination,entryLimit,expandedLimit,completeHost,false);
        }
        static void CheckExtracted(string archive, string destination, int entryLimit, long expandedLimit) {
            ArchiveContents(archive,destination,entryLimit,expandedLimit,true,true);
        }
        static void ArchiveContents(string archive, string destination, int entryLimit, long expandedLimit,
                                    bool completeHost, bool retained) {
            long expanded=0; int files=0;
            var names=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var directories=new HashSet<string>(StringComparer.OrdinalIgnoreCase) { destination };
            using(var zip=ZipFile.OpenRead(archive)) {
                Need(zip.Entries.Count<=entryLimit,"Archive entry limit.");
                // Inspect the complete archive before creating its destination.
                // An archive usually omits directory entries, so count all unique
                // parents too; each is a native pin that stays until setup ends.
                foreach(var entry in zip.Entries) {
                    var name=entry.FullName.Replace('/','\\');
                    Need(!String.IsNullOrEmpty(name) && !Path.IsPathRooted(name) && !name.Contains(":") &&
                        name.Split('\\').Where(p=>p.Length>0).All(p=>p!="." && p!="..") && names.Add(name.TrimEnd('\\')),
                        "Unsafe/duplicate archive entry.");
                    int type=(entry.ExternalAttributes>>16)&0xF000;
                    Need(type==0 || type==0x8000 || type==0x4000,"Archive special-file refusal.");
                    var target=Path.GetFullPath(Path.Combine(destination,name));
                    Need(target.StartsWith(destination+"\\",StringComparison.OrdinalIgnoreCase),"Archive escaped its root.");
                    // Same bound as InstallStorage.Address, checked during the
                    // preflight so a longer maintenance stage writes no payload.
                    Need(target.Length<=240,"Archive path length limit.");
                    bool directory=name.EndsWith("\\",StringComparison.Ordinal);
                    string parent=directory?target.TrimEnd('\\'):Path.GetDirectoryName(target);
                    while(!String.Equals(parent,destination,StringComparison.OrdinalIgnoreCase)) {
                        Need(parent.StartsWith(destination+"\\",StringComparison.OrdinalIgnoreCase),"Archive escaped its root.");
                        directories.Add(parent);
                        Need(directories.Count<=InstallStorage.MaxArchiveDirectories,"Archive directory limit.");
                        parent=Path.GetDirectoryName(parent);
                    }
                    if(!directory) {
                        files=checked(files+1);
                        Need(files<=InstallStorage.MaxArchiveFiles,"Archive file limit.");
                        expanded=checked(expanded+entry.Length); Need(expanded<=expandedLimit,"Expanded archive limit.");
                    }
                }
                if(completeHost) Storage.ReserveArchive(files,directories.Count);
                if(retained) {
                    // Read the exact authenticated archive again, pinning every
                    // retained source file before any of its Python can run.
                    // This works even if recovery has moved root/host aside.
                    var pending=new Stack<string>();pending.Push(destination);
                    while(pending.Count>0) {
                        string folder=pending.Pop();
                        using(var owned=Existing(folder)) {
                            foreach(string path in Directory.EnumerateFileSystemEntries(folder)) {
                                var attributes=File.GetAttributes(path);
                                Need((attributes&FileAttributes.ReparsePoint)==0,"Retained archive contains a link.");
                                if((attributes&FileAttributes.Directory)!=0) {
                                    Need(directories.Contains(path),"Retained archive contains an unlisted folder.");
                                    pending.Push(path);
                                } else {
                                    string relative=path.Substring(destination.Length+1);
                                    Need(names.Contains(relative),"Retained archive contains an unlisted file.");
                                }
                            }
                            owned.Validate();
                        }
                    }
                } else Storage.CreateDirectory(destination);
                foreach(var entry in zip.Entries) {
                    var name=entry.FullName.Replace('/','\\');
                    var target=Path.GetFullPath(Path.Combine(destination,name));
                    if(name.EndsWith("\\",StringComparison.Ordinal)) {
                        if(!retained) Storage.EnsureDirectory(target.TrimEnd('\\'));
                        continue;
                    }
                    if(retained) {
                        Storage.TrustExecutable(target);
                        Need(new FileInfo(target).Length==entry.Length,"Retained archive member size differs.");
                        using(var input=entry.Open()) using(var digest=SHA256.Create()) {
                            string expected=BitConverter.ToString(digest.ComputeHash(input)).Replace("-","").ToLowerInvariant();
                            CheckHash(target,expected);
                        }
                        continue;
                    }
                    Storage.EnsureDirectory(Path.GetDirectoryName(target));
                    using(var input=entry.Open()) using(var output=Storage.CreateFile(target)) {
                        CopyBounded(input,output,entry.Length); Need(output.Length==entry.Length,"Truncated archive entry."); output.Flush(true);
                    }
                    Storage.HoldFile(target,false);
                }
            }
            Storage.Validate();
        }
        static Dictionary<string,string> EnvironmentFor(string uv, string git) {
            var root=Storage.Root;
            var env=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase) {
                {"PATH",Path.GetDirectoryName(uv)+";"+Path.GetDirectoryName(git)+";"+Environment.GetEnvironmentVariable("PATH")},
                {"PYTHONUTF8","1"},{"PYTHONDONTWRITEBYTECODE","1"},{"UV_NO_CONFIG","1"},{"UV_NO_PROGRESS","1"},
                {"UV_NO_BUILD_PACKAGE","amplifier-core"},{"UV_HTTP_TIMEOUT","30"},{"UV_HTTP_RETRIES","2"},
                {"AMPLIFIER_GITHUB_ACCESS","anonymous"},{"GIT_CONFIG_GLOBAL","NUL"},{"GIT_CONFIG_SYSTEM","NUL"},
                {"GIT_TERMINAL_PROMPT","0"},{"GIT_CONFIG_COUNT","3"},{"GIT_CONFIG_KEY_0","credential.helper"},
                {"GIT_CONFIG_VALUE_0",""},{"GIT_CONFIG_KEY_1","core.askPass"},{"GIT_CONFIG_VALUE_1",""},
                {"GIT_CONFIG_KEY_2","core.longpaths"},{"GIT_CONFIG_VALUE_2","true"}
            };
            foreach(var pair in new[]{"UV_CACHE_DIR:cache","UV_TOOL_DIR:tools","UV_TOOL_BIN_DIR:tool-bin","UV_PYTHON_INSTALL_DIR:python",
                "UV_PYTHON_BIN_DIR:python-bin","TEMP:temp","TMP:temp","AMPLIFIER_WEB_HOME:app","AMPLIFIER_HOME:shared",
                "AMPLIFIER_SESSION_STATE_HOME:ownership","AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH:shared\\projects","AMPLIFIER_UNIFIED_IMPORT_HOME:shared"}) {
                int split=pair.IndexOf(':'); env.Add(pair.Substring(0,split),Path.Combine(root,pair.Substring(split+1)));
            }
            return env;
        }
        static async Task<string> Drain(StreamReader reader, int maximum, bool rejectOverflow) {
            var buffer=new char[4096]; int size; long total=0; var text=new StringBuilder();
            while((size=await reader.ReadAsync(buffer,0,buffer.Length).ConfigureAwait(false))>0) {
                total+=size;
                int remaining=maximum-text.Length;
                if(remaining>0) text.Append(buffer,0,Math.Min(size,remaining));
            }
            if(rejectOverflow && total>maximum) throw new IOException("Child output limit.");
            return text.ToString();
        }
        static string Child(string executable, string[] arguments, Dictionary<string,string> environment) {
            Need(Path.IsPathRooted(executable),"Child executable must be absolute.");
            Storage.TrustExecutable(executable);
            var info=new ProcessStartInfo(executable,String.Join(" ",arguments.Select(Quote))) {
                UseShellExecute=false,CreateNoWindow=true,WorkingDirectory=Storage.Root,
                RedirectStandardOutput=true,RedirectStandardError=true,StandardOutputEncoding=Utf8,StandardErrorEncoding=Utf8
            };
            foreach(var key in info.EnvironmentVariables.Keys.Cast<string>().ToArray()) {
                var upper=key.ToUpperInvariant();
                // BASH_ENV and exported functions are shell startup code: a setup
                // child must not run them or let them replace the commands it checks.
                if(upper.StartsWith("UV_") || upper.StartsWith("PIP_") || upper.StartsWith("GIT_") || upper.EndsWith("_API_KEY") ||
                    upper.EndsWith("_TOKEN") || upper.StartsWith("BASH_FUNC_") ||
                    new[]{"PYTHONHOME","PYTHONPATH","VIRTUAL_ENV","SSH_ASKPASS","AWS_ACCESS_KEY_ID","AWS_SECRET_ACCESS_KEY","AZURE_CLIENT_SECRET","BASH_ENV"}.Contains(upper))
                    info.EnvironmentVariables.Remove(key);
            }
            foreach(var pair in environment) info.EnvironmentVariables[pair.Key]=pair.Value;
            using(var process=new Process {StartInfo=info}) {
                process.Start();
                // Drain independently and never publish child bodies. Bootstrap is
                // synchronous; no application host starts before the pins release.
                var stdout=Drain(process.StandardOutput,1048576,true);
                var stderr=Drain(process.StandardError,65536,false);
                process.WaitForExit();
                Task.WaitAll(stdout,stderr); Log("child exit "+process.ExitCode.ToString(CultureInfo.InvariantCulture));
                int sequence=++ChildSequence;
                if(process.ExitCode!=0) {
                    // These are sensitive, bounded PRIVATE diagnostics, never
                    // public status fields. Do not discard the only failure cause.
                    string name=ChildPrefix+sequence.ToString(CultureInfo.InvariantCulture);
                    PrivateText(Path.Combine(Storage.Root,name+".stderr.txt"),stderr.Result);
                    var failure=new Dictionary<string,object> {
                        {"stage",Stage},{"exitCode",process.ExitCode},{"stderrFile",name+".stderr.txt"},
                        {"stderrCharacterLimit",65536},{"mayBeTruncated",stderr.Result.Length==65536}
                    };
                    if(ChildPrefix.StartsWith("upgrade-",StringComparison.Ordinal)) {
                        PrivateText(Path.Combine(Storage.Root,name+".stdout.txt"),stdout.Result);
                        failure.Add("stdoutFile",name+".stdout.txt");failure.Add("stdoutCharacterLimit",1048576);
                    }
                    PrivateText(Path.Combine(Storage.Root,name+".failure.json"),Json.Serialize(failure));
                }
                Need(process.ExitCode==0,"Bootstrap child failed; partial state retained, no automatic retry.");
                return stdout.Result.Trim();
            }
        }
        static string Helper(string name, string url, string hash, string executable) {
            var archive=Path.Combine(Storage.Root,name+".zip"); CopyOrDownload(url,archive,134217728); CheckHash(archive,hash);
            var destination=Path.Combine(Storage.Root,name); Extract(archive,destination);
            var result=Path.Combine(destination,executable); Need(File.Exists(result),"Helper entry missing.");
            return result;
        }
        static string PrivateGit(string python, string archive, Dictionary<string,string> environment) {
            // The agent's shell tool needs bash.exe and core utilities; MinGit has
            // neither. The complete official distribution is tar.bz2 only, which
            // the in-box framework cannot read. Setup's private Python unpacks the
            // already verified archive: no other tool is acquired or executed.
            string root=Storage.Root, destination=Path.Combine(root,"git"), unpacker=Path.Combine(root,"private-git.py");
            PrivateText(unpacker,Utf8.GetString(Convert.FromBase64String(NativePins.ShellGitUnpacker)));
            Storage.CreateDirectory(destination); Storage.EnableToolWrites(destination);
            PrivateText(Path.Combine(root,"private-git.json"),
                Child(python,new[]{"-I","-S","-B",unpacker,"--archive",archive,"--destination",destination},environment));
            // The archive keeps its components' notices but not Git's own license.
            string notice=Path.Combine(destination,"LICENSE.txt");
            CopyOrDownload(NativePins.ShellGitLicenseUrl,notice,1048576); CheckHash(notice,NativePins.ShellGitLicenseHash);
            string git=Path.Combine(destination,"cmd","git.exe"), bash=Path.Combine(destination,"bin","bash.exe");
            Need(File.Exists(git) && File.Exists(bash),"Private Git or its shell is missing.");
            // The agent's shell tool starts this same entry. Prove on this PC that
            // it runs and that its Git is this installation's pinned Git, by
            // location and version, before setup reports a usable installation.
            // A program outside this private tree would appear as a drive path (/c/...).
            string[] shell=Child(bash,new[]{"-c","command -v git && git --version"},environment)
                .Split(new[]{'\r','\n'},StringSplitOptions.RemoveEmptyEntries);
            Need(shell.Length==2 && Regex.IsMatch(shell[0],"^/(ucrt64/bin|cmd|bin)/git$",RegexOptions.CultureInvariant) &&
                shell[1]=="git version "+NativePins.ShellGitVersion,"The private shell did not run its own Git.");
            return git;
        }
        [DllImport("advapi32.dll",SetLastError=true)]
        static extern bool GetTokenInformation(IntPtr token,int kind,out int value,int size,out int length);
        internal static string Elevation() {
            // "none": an ordinary sign-in. "run-as-administrator": this one program
            // was elevated. "always-administrator": the account runs every program
            // elevated (User Account Control off, or the built-in Administrator).
            using(var identity=WindowsIdentity.GetCurrent()) {
                if(!new WindowsPrincipal(identity).IsInRole(WindowsBuiltInRole.Administrator)) return "none";
                int type,length;  // TokenElevationType: 2 is a full token beside a limited one.
                if(!GetTokenInformation(identity.Token,18,out type,4,out length)) return "administrator";
                return type==2 ? "run-as-administrator" : "always-administrator";
            }
        }
        internal static void Platform() {
            // Setup never continues elevated: its files would belong to the
            // administrators group, not to the person, and it needs no such right.
            string elevation=Elevation();
            if(elevation=="run-as-administrator") throw new SetupStop(
                "Setup was started with \"Run as administrator\". Amplifier installs for your own Windows account and does not need administrator rights.",
                "Close this window. Open the setup file again with a double-click, not with \"Run as administrator\".");
            if(elevation=="always-administrator") throw new SetupStop(
                "This Windows sign-in runs every program as administrator. User Account Control is off, or this is the built-in Administrator account. Amplifier installs for one person without administrator rights.",
                "Sign in to Windows with a standard account, or turn User Account Control on. Then run setup again.");
            if(elevation!="none") throw new SetupStop(
                "Setup is running with administrator rights. Amplifier installs for your own Windows account and does not need them.",
                "Close this window. Open the setup file again with a double-click, from a standard Windows sign-in.");
            var unsupported=new SetupStop("Amplifier needs Windows 11 on a PC with a 64-bit Intel or AMD processor. This PC has a different Windows version or processor.",
                "Use a PC with Windows 11 and an Intel or AMD processor. Windows on ARM processors is not supported yet.");
            if(Environment.OSVersion.Platform!=PlatformID.Win32NT || !Environment.Is64BitProcess) throw unsupported;
            using(var search=new ManagementObjectSearcher("SELECT BuildNumber,ProductType,OSArchitecture FROM Win32_OperatingSystem"))
            foreach(ManagementObject os in search.Get()) if(!(Int32.Parse((string)os["BuildNumber"],CultureInfo.InvariantCulture)>=22000 &&
                Convert.ToInt32(os["ProductType"],CultureInfo.InvariantCulture)==1 && (string)os["OSArchitecture"]=="64-bit")) throw unsupported;
            using(var search=new ManagementObjectSearcher("SELECT Architecture FROM Win32_Processor"))
            foreach(ManagementObject cpu in search.Get()) if(Convert.ToInt32(cpu["Architecture"],CultureInfo.InvariantCulture)!=9) throw unsupported;
        }
        static InstallStorage Existing(string root) {
            // Pin an existing folder and every folder above it, with the checks of
            // the private folders that setup creates. Creates and repairs nothing.
            return new InstallStorage(Path.GetDirectoryName(root),Path.GetFileName(root),true);
        }
        internal static string RootState(string root) {
            // Setup removes or starts only what it made. Marker files alone do not
            // prove that: another account could plant them where it may create
            // folders. They count only inside a folder that this person owns, that
            // no other account can change, and that is not a link.
            if(!Directory.Exists(root)) return File.Exists(root)?"foreign":"absent";
            try { using(Existing(root)) return Marked(root); }
            catch(IOException error) {
                // The folder itself failed a policy check (link, owner, access for
                // another account). A refused folder above it is a different stop,
                // which names that folder. A folder that Windows would not open
                // (in use) is not classified at all.
                if(error.Data.Contains("path") && String.Equals(Path.GetFullPath((string)error.Data["path"]),
                    Path.GetFullPath(root),StringComparison.OrdinalIgnoreCase)) return "foreign";
                throw;
            }
        }
        static string Marked(string root) {
            // "installed" only after setup finished its installation. "unfinished"
            // is setup's own earlier attempt, or an empty folder: the app never ran
            // from it, so it holds no chats or settings. "damaged" has setup's first
            // marker and app data, but no completion record: it is never removed.
            if(File.Exists(Path.Combine(root,"consumer-adoption-operation.json"))) {
                // A partial cutover can own the existing task. Its program and
                // rollback evidence are never unfinished-install cleanup.
                return File.Exists(Path.Combine(root,Complete))?"installed":"adoption-pending";
            }
            if(File.Exists(Path.Combine(root,Complete))) return "installed";
            bool used=new[]{"app","shared","ownership","capture","import","workspace",SourceStore,EarlierSourceStore}.Any(name=>{
                string folder=Path.Combine(root,name);
                return Directory.Exists(folder) && Directory.EnumerateFileSystemEntries(folder).Any();});
            if(File.Exists(Path.Combine(root,Started))) return used?"damaged":"unfinished";
            return Directory.EnumerateFileSystemEntries(root).Any()?"foreign":"unfinished";
        }
        internal static void RemoveUnfinished(string root) {
            // The only removal of setup's folder. Check again at the moment of
            // removal, not from an earlier answer. The folder and every folder
            // above it stay pinned while its contents go, so nothing can put a
            // link in its place meanwhile. Extended-length paths reach entries
            // beyond the ordinary Windows limit.
            using(Existing(root)) {
                Need(Marked(root)=="unfinished","The folder is not an unfinished setup attempt.");
                string saved=SaveDiagnostics(root); if(saved!=null) Diagnostics=saved;
                if(saved==null && (File.Exists(Path.Combine(root,"install.log")) ||
                        Directory.GetFiles(root,"child-*").Length!=0))
                    throw new IOException("Setup diagnostics could not be preserved.");
                RemoveContents("\\\\?\\"+Path.GetFullPath(root),Started);
            }
            Directory.Delete(root,false);  // Empty now. A link here would go as a link.
        }
        static void RemoveContents(string folder, string last) {
            // The started marker goes last: a removal that stops part-way leaves a
            // folder that the next setup run still recognizes as its own.
            foreach(string entry in Directory.GetFileSystemEntries(folder)) {
                if(last!=null && String.Equals(Path.GetFileName(entry),last,StringComparison.OrdinalIgnoreCase)) continue;
                var attributes=File.GetAttributes(entry);
                if((attributes&FileAttributes.ReadOnly)!=0) File.SetAttributes(entry,attributes&~FileAttributes.ReadOnly);
                if((attributes&FileAttributes.Directory)==0) File.Delete(entry);
                // A link goes as a link; its target is never entered.
                else if((attributes&FileAttributes.ReparsePoint)!=0) Directory.Delete(entry,false);
                else { RemoveContents(entry,null); Directory.Delete(entry,false); }
            }
            string marker=last==null?null:Path.Combine(folder,last);
            if(marker!=null && File.Exists(marker)) { File.SetAttributes(marker,FileAttributes.Normal); File.Delete(marker); }
        }
        internal static IDisposable PinInstalled(string root, string program) {
            // Check again at the moment of use. The caller keeps the result while
            // Windows starts the program: the folder, the folders above it and the
            // program file cannot be replaced meanwhile.
            var storage=Existing(root);
            try {
                Need(Marked(root)=="installed","The folder is not a finished installation.");
                storage.TrustExecutable(program);
                return storage;
            } catch { storage.Dispose(); throw; }
        }
        internal static string SignInTask(out string program) {
            program=null;
            // One sign-in task exists per Windows account: "present" means that an
            // Amplifier installation already starts for this person. The app reads
            // the same registration with the same rule: only "not found" is absent.
            try {
                dynamic service=Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service",true));
                try {
                    service.Connect();
                    string name;
                    using(var identity=WindowsIdentity.GetCurrent()) name="AmplifierUnified-"+identity.User.Value;
                    dynamic task;
                    try { task=service.GetFolder("\\").GetTask(name); }
                    catch(Exception error) {
                        for(Exception inner=error;inner!=null;inner=inner.InnerException)
                            if(inner.HResult==unchecked((int)0x80070002)) return "absent";
                        return "unavailable";
                    }
                    // A registration whose program was deleted can never start.
                    try {
                        foreach(dynamic action in task.Definition.Actions)
                            if((int)action.Type==0 && File.Exists((string)action.Path)) { program=(string)action.Path; return "present"; }
                        return "leftover";
                    } catch(Exception) { return "present"; }
                } finally { Marshal.FinalReleaseComObject(service); }
            } catch(Exception) { return "unavailable"; }
        }
        internal static string Precheck(out string state) {
            Stage="Checking this PC";
            Platform();
            string parent=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string root=Path.Combine(parent,RootName);
            if(root.Length>MaxRootLength) throw new SetupStop(
                "Amplifier cannot install for this Windows account. Its folder would be "+root+", and that path is too long for Windows ("+
                root.Length.ToString(CultureInfo.InvariantCulture)+" characters; the limit is "+MaxRootLength.ToString(CultureInfo.InvariantCulture)+").",
                "Use a Windows account with a shorter name.");
            try { InstallStorage.Check(parent); }
            catch(IOException error) {
                if(error.Data.Contains("path")) throw;  // Explain names the refused folder.
                throw new SetupStop(
                    "Amplifier cannot install for this Windows account. Setup does not accept the path of its folder: "+root,
                    "Use a Windows account whose profile folder is on a local disk and has an ordinary name.");
            }
            state=RootState(root);
            string existingProgram=null;
            string existingTask=state=="installed"?"absent":SignInTask(out existingProgram);
            if(state=="foreign" && existingTask=="present") {
                // Program bytes get a separate bounded root. The Python owner
                // later authenticates the entire old task and preserves its roots.
                root=Path.Combine(parent,"AmplifierApp");
                Need(root.Length<=MaxRootLength,"The packaged program folder is too long.");
                state=RootState(root);
            }
            if(state=="adoption-pending") return root;
            if(state!="installed" && new DriveInfo(Path.GetPathRoot(root)).AvailableFreeSpace<4L*1024*1024*1024) throw new SetupStop(
                "The disk "+Path.GetPathRoot(root)+" has less than 4 GB of free space. Amplifier needs that space for its files.",
                "Make at least 4 GB of disk space free. Then run setup again.");
            if(state=="foreign") throw new SetupStop(
                "The folder "+root+" already exists, and this setup did not create it. Setup does not change a folder that belongs to something else.",
                "If another program uses that folder, do not change it: Amplifier cannot install for this Windows account yet. "+
                "If you do not need the folder, move or rename it. Then run setup again.");
            if(state=="damaged") throw new SetupStop(
                "The folder "+root+" holds an Amplifier installation, but its setup record is incomplete. Setup does not remove it, because it can hold your chats and settings.",
                "Move or rename that folder. Then run setup again.");
            string program=null;
            string task=state=="installed"?"absent":existingTask;
            program=existingProgram;
            if(task=="unavailable") throw new SetupStop(
                "Setup cannot read Windows Task Scheduler. Amplifier uses it to start when you sign in.",
                "Restart Windows. Then run setup again.");
            if(task=="leftover") {
                string entry;
                using(var identity=WindowsIdentity.GetCurrent()) entry="AmplifierUnified-"+identity.User.Value;
                throw new SetupStop(
                    "Windows still has a start entry for an earlier Amplifier installation whose files were deleted. Windows can start only one Amplifier for your account.",
                    "Open the Start menu, type Task Scheduler and open it. Select Task Scheduler Library. Select the task named "+entry+
                    ", press the Delete key and confirm. Then run setup again.");
            }
            if(task=="present") {
                var plan=ConsumerSelection(NativePins.ConsumerPlan);
                if(Text(plan,"kind")!="windows-consumer-packaged") throw new SetupStop(
                    "This setup cannot preserve the existing installation.",
                    "Download the current Amplifier setup file and run it again.");
                state=state=="unfinished"?"adopt-unfinished":"adopt";
            }
            return root;
        }
        internal static string[] Explain(Exception error, string stage, bool installed) {
            // Cause and next step in plain language. Never exception text, child
            // output or values from the network.
            var stop=error as SetupStop;
            if(stop!=null) return new[]{stop.Message,stop.Next};
            if(installed) return new[]{"Amplifier is installed, but setup stopped at this step: "+stage+".",
                "Run this setup file again and select Yes to open Amplifier."};
            if(error.Data.Contains("path")) {
                string path=(string)error.Data["path"];
                if(error is System.ComponentModel.Win32Exception) return new[]{
                    "Windows did not let setup check the folder "+path+". Another program may be using it.",
                    "Restart Windows. Then run setup again."};
                return error.Message.StartsWith("Foreign mutation",StringComparison.Ordinal)
                    ? new[]{"Windows lets other accounts on this PC change the folder "+path+". Setup does not use a folder below it, because another account could then replace Amplifier's files.",
                        "Ask the person who manages this PC to correct the permissions of that folder. Then run setup again."}
                    : new[]{"Setup cannot create its private folder. Windows refused the folder "+path+", or its permissions are not the usual ones.",
                        "Check that "+path+" is on a local disk of this PC and belongs to your account. Then run setup again."};
            }
            if(error.Message=="Artifact SHA-256 mismatch.") return new[]{"A file that setup downloaded was damaged or changed on the way.",
                "Run setup again. If this message returns, download a new copy of the setup file."};
            // ERROR_DISK_FULL and ERROR_HANDLE_DISK_FULL as Win32 HRESULTs.
            if(error.HResult==unchecked((int)0x80070070) || error.HResult==unchecked((int)0x80070027)) return new[]{
                "The disk of this PC is full.","Make at least 4 GB of disk space free. Then run setup again."};
            bool network=error is WebException || stage.StartsWith("Downloading",StringComparison.Ordinal) ||
                stage.StartsWith("Installing Python",StringComparison.Ordinal) || stage.StartsWith("Installing Amplifier",StringComparison.Ordinal);
            return network
                ? new[]{"Setup could not finish this step: "+stage+". It downloads files from the internet during this step.",
                    "Check that this PC is connected to the internet. Then run setup again. If your organization filters downloads, github.com and pypi.org must be reachable."}
                : new[]{"Setup could not finish this step: "+stage+".","Run setup again."};
        }
        internal static Dictionary<string,object> FailureSummary(Exception error, string stage) {
            // Only source-owned reason codes, a bounded stage and the exception's
            // type/number. Raw messages, inner errors, paths and network/child
            // output can contain credentials and never enter this record.
            string reason="unclassified";
            switch(error.Message) {
                case "Bootstrap pin budget exceeded.": reason="pin-capacity"; break;
                case "Bootstrap archive pin reservation refused.": reason="archive-pin-reservation"; break;
                case "Archive entry limit.": reason="archive-entry-limit"; break;
                case "Archive file limit.": reason="archive-file-limit"; break;
                case "Archive directory limit.": reason="archive-directory-limit"; break;
                case "Expanded archive limit.": reason="archive-expanded-limit"; break;
                case "Unsafe/duplicate archive entry.": reason="archive-member"; break;
                case "Archive special-file refusal.": reason="archive-file-type"; break;
                case "Archive escaped its root.": reason="archive-path"; break;
                case "Archive path length limit.": reason="archive-path-length"; break;
                case "Truncated archive entry.": reason="archive-truncated"; break;
                case "Artifact SHA-256 mismatch.": reason="artifact-digest"; break;
                case "Complete host size differs.": reason="artifact-size"; break;
            }
            string type=error.GetType().FullName;
            if(type==null || type.Length>160 || !Regex.IsMatch(type,"\\A[A-Za-z0-9._+]+\\z")) type="Exception";
            if(stage==null || stage.Length>120 || !Regex.IsMatch(stage,"\\A[A-Za-z0-9 ()-]+\\z")) stage="unknown";
            return new Dictionary<string,object>{{"schema",1},{"stage",stage},{"type",type},
                {"hresult",error.HResult},{"reason",reason}};
        }
        internal static bool RecordFailure(string root, Exception error) {
            // InstallConsumer's outer catch runs after its using block disposed
            // Storage. Reopen with the same private owner; never use that disposed
            // instance or let a logging failure replace the original exception.
            try {
                using(var owned=Existing(root)) {
                    string log=Path.Combine(root,"install.log");
                    if(!File.Exists(log)) using(var empty=owned.CreateFile(log)) empty.Flush(true);
                    owned.HoldFile(log,true);
                    byte[] bytes=Utf8.GetBytes(Json.Serialize(FailureSummary(error,FailedStage??Stage))+"\r\n");
                    if(new FileInfo(log).Length+bytes.Length>1048576) return false;
                    using(var output=owned.OpenAppend(log)) { output.Write(bytes,0,bytes.Length); output.Flush(true); }
                    Diagnostics=log;
                    return true;
                }
            } catch(Exception) { return false; }
        }
        internal static string SaveDiagnostics(string root) {
            // The unfinished folder is removed. Keep its small private records for
            // support in a new private folder of the same kind, created exclusively
            // beside it under the already-validated parent. A managed account's
            // unrelated Temp permissions must not discard the original failure.
            try {
                var files=Directory.GetFiles(root,"install.log").Concat(Directory.GetFiles(root,"child-*")).Take(33).ToArray();
                if(files.Length==0) return null;
                Need(files.Length<=32,"Setup diagnostic file limit.");
                string parent=Path.GetDirectoryName(root);
                string name="AmplifierSetupLog-"+DateTime.Now.ToString("yyyyMMdd-HHmmss",CultureInfo.InvariantCulture)+
                    "-"+Guid.NewGuid().ToString("N").Substring(0,6);
                using(var source=Existing(root)) {
                    foreach(string file in files) {
                        source.HoldFile(file,false);
                        Need(new FileInfo(file).Length<=1048576,"Setup diagnostic size limit.");
                    }
                    using(var storage=new InstallStorage(parent,name)) {
                        foreach(string file in files) {
                            using(var input=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.Read))
                            using(var output=storage.CreateFile(Path.Combine(storage.Root,Path.GetFileName(file)))) {
                                CopyBounded(input,output,1048576); output.Flush(true);
                            }
                        }
                        return storage.Root;
                    }
                }
            } catch(Exception) { return null; }
        }
        static string Shortcut(string python, string launcher, bool background) {
            var entry=background?Path.Combine(Path.GetDirectoryName(python),"pythonw.exe"):python;
            Need(File.Exists(entry),"Installed windowless launcher missing.");
            var path=Path.Combine(Storage.Root,"Launch Unified.lnk"); using(var file=Storage.CreateFile(path)) file.Flush(true);
            dynamic shell=Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell",true));
            try {
                dynamic shortcut=shell.CreateShortcut(path);
                try {
                    shortcut.TargetPath=entry; shortcut.Arguments="-I -B "+Quote(launcher)+(background?" --background":"");
                    shortcut.WorkingDirectory=Storage.Root; shortcut.Description="Experimental Amplifier - owner sign-in background host";
                    shortcut.Save();
                } finally { System.Runtime.InteropServices.Marshal.FinalReleaseComObject(shortcut); }
            } finally { System.Runtime.InteropServices.Marshal.FinalReleaseComObject(shell); }
            Storage.HoldFile(path,false); return path;
        }
        internal static string ConsumerRequirements(object value) {
            Need(value is object[] || value is ArrayList,"Invalid consumer graph.");
            var rows=((IEnumerable)value).Cast<object>().Take(257).ToArray();
            Need(rows.Length>0 && rows.Length<=256,"Invalid consumer graph.");
            var lines=new List<string>(); var names=new HashSet<string>(StringComparer.Ordinal);
            foreach(var raw in rows) {
                var row=raw as Dictionary<string,object>; Need(row!=null,"Invalid consumer component.");
                string name=Text(row,"name"), version=Text(row,"version");
                Need(Regex.IsMatch(name,@"^[a-z0-9][a-z0-9-]*$") && names.Add(name) &&
                    Regex.IsMatch(version,@"^[A-Za-z0-9.!+_-]+$"),"Invalid consumer component identity.");
                if(name=="amplifier-unified") continue;
                if(row.ContainsKey("url")) {
                    string url=Text(row,"url"), revision=Text(row,"revision");
                    Need(Regex.IsMatch(url,@"^https://github\.com/microsoft/amplifier[-a-z0-9]*(?:\.git)?$") &&
                        Regex.IsMatch(revision,"^[a-f0-9]{40}$"),"Unqualified consumer source.");
                    string subdir=row.ContainsKey("subdirectory")?Text(row,"subdirectory"):"";
                    Need(subdir=="" || (Regex.IsMatch(subdir,@"^[A-Za-z0-9_/-]+$") &&
                        subdir.Split('/').All(p=>p!="" && p!="." && p!="..")),"Unsafe component subdirectory.");
                    lines.Add(name+" @ git+"+url+"@"+revision+(subdir==""?"":"#subdirectory="+subdir));
                } else lines.Add(name+"=="+version);
            }
            Need(names.Contains("amplifier-unified"),"Consumer app identity missing.");
            lines.Sort(StringComparer.Ordinal); return String.Join("\n",lines)+"\n";
        }
        static string ConsumerShortcut(string python, string root, string name, string operation) {
            string entry=Path.Combine(Path.GetDirectoryName(python),"pythonw.exe");
            Need(File.Exists(entry),"Installed windowless launcher missing.");
            string path=Path.Combine(root,name+".lnk");
            using(var file=Storage.CreateFile(path)) file.Flush(true);
            dynamic shell=Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell",true));
            try {
                dynamic shortcut=shell.CreateShortcut(path);
                try {
                    shortcut.TargetPath=entry;
                    shortcut.Arguments="-B -I -m amplifier_web.windows_consumer --root "+Quote(root)+operation;
                    shortcut.WorkingDirectory=Path.Combine(root,"workspace");
                    shortcut.Description="Amplifier - start or reopen your background app";
                    shortcut.Save();
                } finally {System.Runtime.InteropServices.Marshal.FinalReleaseComObject(shortcut);}
            } finally {System.Runtime.InteropServices.Marshal.FinalReleaseComObject(shell);}
            Storage.HoldFile(path,false);return path;
        }
        static string HashFile(string path) {
            using(var input=File.OpenRead(path)) using(var digest=SHA256.Create())
                return BitConverter.ToString(digest.ComputeHash(input)).Replace("-","").ToLowerInvariant();
        }
        static string ConsumerPython(string root, bool windowless) {
            string receipt=Path.Combine(root,"consumer-install.json");
            string legacy=Path.Combine(root,"tools","amplifier-unified","Scripts",windowless?"pythonw.exe":"python.exe");
            // Retained folders predate the packaged selector. Keep their existing
            // program lookup and missing-program diagnostic; PinInstalled still
            // proves the completed private folder before either program starts.
            if(!File.Exists(receipt)) return legacy;
            Need(new FileInfo(receipt).Length<=1048576,"Consumer receipt exceeds limit.");
            var value=Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(receipt));
            bool packaged=Text(value,"kind")=="windows-consumer-packaged";
            return packaged?Path.Combine(root,"host","python",windowless?"pythonw.exe":"python.exe"):legacy;
        }
        static Dictionary<string,object> ConsumerSelection(string encoded) {
            byte[] planBytes=Convert.FromBase64String(encoded);
            Need(planBytes.Length<=262144,"Consumer plan exceeds limit.");
            var plan=Json.Deserialize<Dictionary<string,object>>(Utf8.GetString(planBytes));
            bool packaged=plan!=null && Text(plan,"kind")=="windows-consumer-packaged";
            Need(plan!=null && (packaged || Text(plan,"kind")=="windows-consumer-preview") &&
                plan["schema"] is int && (int)plan["schema"]==(packaged?2:1) &&
                Regex.IsMatch(Text(plan,"source"),"^[a-f0-9]{40}$") &&
                Regex.IsMatch(Text(plan,"version"),@"^\d+\.\d+\.\d+$") &&
                (packaged || Regex.IsMatch(Text(plan,"python"),@"^3\.13\.\d+$")),"Invalid consumer release plan.");
            var artifact=Object(plan,packaged?"delivery":"artifact");
            string version=Text(plan,"version");
            string asset=packaged?"amplifier-unified-"+version+"-windows-x86_64.zip":"amplifier_unified-"+version+"-py3-none-any.whl";
            Need(Text(artifact,"url")=="https://github.com/microsoft/amplifier-unified/releases/download/v"+version+"/"+asset &&
                Regex.IsMatch(Text(artifact,"sha256"),"^[a-f0-9]{64}$"),"Invalid consumer artifact.");
            if(packaged) Need(Text(artifact,"target")=="windows-x86_64" &&
                Regex.IsMatch(Text(artifact,"manifestSha256"),"^[a-f0-9]{64}$") && NativePins.ConsumerCommand.Length>0,
                "Invalid complete host selection.");
            return plan;
        }
        static string InstallConsumer(string encoded, string root, string state) {
            var plan=ConsumerSelection(encoded);
            bool packaged=Text(plan,"kind")=="windows-consumer-packaged";
            var artifact=Object(plan,packaged?"delivery":"artifact");
            string version=Text(plan,"version");
            string name=packaged?"host.zip":"amplifier_unified-"+version+"-py3-none-any.whl";
            string python=null,shortcut=null;
            bool created=false;
            bool adopting=state=="adopt" || state=="adopt-unfinished";
            try {
            if(state=="unfinished" || state=="adopt-unfinished") {
                Stage="Removing an unfinished earlier setup";
                try { RemoveUnfinished(root); Aftermath="Setup removed the files of an earlier unfinished attempt."; }
                catch(Exception) {
                    Aftermath="Files of the earlier attempt remain in "+root+".";
                    throw new SetupStop(
                        "Setup could not remove the files of an earlier setup attempt in "+root+". A program may still use them.",
                        "Restart Windows. Then run setup again.");
                }
            }
            Stage="Preparing the Amplifier folder";
            using(Storage=new InstallStorage(Path.GetDirectoryName(root),Path.GetFileName(root))) {
                created=true;
                Need(String.Equals(Storage.Root,root,StringComparison.OrdinalIgnoreCase),"Installation folder differs.");
                // The first file marks this folder as setup's own unfinished work.
                PrivateText(Path.Combine(root,Started),"{\"schema\":1}");
                LogPath=Path.Combine(root,"install.log");PrivateText(LogPath,"");
                foreach(string relative in new[]{"app","shared","ownership","capture","import",SourceStore,"workspace","cache","python","python-bin","tools","tool-bin","temp"})
                    Storage.EnsureDirectory(Path.Combine(root,relative));
                foreach(string relative in new[]{"","cache","python","python-bin","tools","tool-bin","temp"})
                    Storage.EnableToolWrites(Path.Combine(root,relative));
                Stage="Downloading setup tools";
                string uv=Helper("uv",NativePins.UvUrl,NativePins.UvHash,"uv.exe");
                foreach(var license in NativePins.UvLicenses) {
                    string notice=Path.Combine(root,"uv",license.Key);
                    CopyOrDownload(NativePins.UvLicenseSource+"/"+license.Key,notice,1048576);
                    CheckHash(notice,license.Value);
                }
                string gitArchive=Path.Combine(root,"git.tar.bz2");
                CopyOrDownload(NativePins.ShellGitUrl,gitArchive,268435456); CheckHash(gitArchive,NativePins.ShellGitHash);
                string git=Path.Combine(root,"git","cmd","git.exe");
                var env=EnvironmentFor(uv,git);
                env["AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH"]=Path.Combine(root,"capture");
                env["AMPLIFIER_UNIFIED_IMPORT_HOME"]=Path.Combine(root,"import");
                env["AMPLIFIER_SOURCE_STORE"]=Path.Combine(root,SourceStore);
                string basePython;
                if(packaged) {
                    Stage="Unpacking Amplifier";
                    string archive=Path.Combine(root,"host.zip");
                    // A full native client places the exact selected archive beside setup.
                    string included=Path.Combine(Path.GetDirectoryName(System.Reflection.Assembly.GetExecutingAssembly().Location),"host.zip");
                    CopyOrDownload(File.Exists(included)?included:Text(artifact,"url"),archive,8589934592L);
                    CheckHash(archive,Text(artifact,"sha256"));
                    Need((plan["bytes"] is int || plan["bytes"] is long) &&
                        new FileInfo(archive).Length==Convert.ToInt64(plan["bytes"]),"Complete host size differs.");
                    Extract(archive,Path.Combine(root,"host"),200001,8589934592L,true);
                    CheckHash(Path.Combine(root,"host","bundle.json"),Text(artifact,"manifestSha256"));
                    basePython=Path.Combine(root,"host","python","python.exe");
                    Storage.EnsureDirectory(Path.Combine(root,"bin"));
                    string command=Path.Combine(root,"bin","amplifier-unified.exe");
                    using(var output=Storage.CreateFile(command)) {
                        byte[] bytes=Convert.FromBase64String(NativePins.ConsumerCommand); output.Write(bytes,0,bytes.Length); output.Flush(true);
                    }
                    Storage.HoldFile(command,false);
                } else {
                    Stage="Installing Python";
                    string patch=Text(plan,"python");
                    Child(uv,new[]{"python","install",patch,"--no-bin","--no-registry"},env);
                    basePython=Child(uv,new[]{"python","find","--no-project","--managed-python",patch},env);
                    Need(basePython.StartsWith(Path.Combine(root,"python")+"\\",StringComparison.OrdinalIgnoreCase),"Interpreter escaped private installation.");
                    Child(basePython,new[]{"-I","-S","-c","import sys,sysconfig,struct; assert sys.platform=='win32' and '.'.join(map(str,sys.version_info[:3]))==sys.argv[1] and sys.version_info[:2]==(3,13) and struct.calcsize('P')==8 and not sysconfig.get_config_var('Py_GIL_DISABLED')",patch},env);
                }
                Stage="Installing Git and shell tools (this takes a few minutes)";
                Need(PrivateGit(basePython,gitArchive,env)==git,"Private Git entry differs.");
                if(packaged) {
                    python=basePython;
                    string command=Path.Combine(root,"bin","amplifier-unified.exe");
                    PrivateText(Path.Combine(root,"consumer-install.json"),Json.Serialize(new Dictionary<string,object>{
                        {"schema",2},{"kind","windows-consumer-packaged"},{"version",version},{"revision",Text(plan,"source")},
                        {"delivery",artifact},{"launcherSha256",HashFile(command)},{"uv",uv},{"git",git}}));
                } else {
                Stage="Downloading Amplifier";
                string wheel=Path.Combine(root,name);CopyOrDownload(Text(artifact,"url"),wheel,134217728);
                CheckHash(wheel,Text(artifact,"sha256"));
                Need(artifact["bytes"] is int && new FileInfo(wheel).Length==(int)artifact["bytes"],"Consumer artifact size differs.");
                string requirements=Path.Combine(root,"components.txt");
                PrivateText(requirements,ConsumerRequirements(plan["graph"]));
                Stage="Installing Amplifier (this takes a few minutes)";
                Child(uv,new[]{"tool","install","--python",basePython,"--link-mode","copy",
                    "--overrides",requirements,"--with-requirements",requirements,wheel},env);
                python=Path.Combine(root,"tools","amplifier-unified","Scripts","python.exe");
                Need(File.Exists(python),"Installed application interpreter missing.");
                PrivateText(Path.Combine(root,"consumer-install.json"),Json.Serialize(new Dictionary<string,object>{
                    {"schema",1},{"kind","windows-consumer-preview"},{"version",version},{"revision",Text(plan,"source")},
                    {"artifact",new Dictionary<string,object>{{"url",Text(artifact,"url")},{"sha256",Text(artifact,"sha256")},{"path",wheel}}},
                    {"graph",plan["graph"]},{"uv",uv},{"git",git}}));
                }
                Stage="Checking the installation";
                Child(python,new[]{"-I","-B","-m","amplifier_web.windows_consumer","--root",root,"--audit"},env);
                if(!packaged) Child(uv,new[]{"pip","check","--python",python},env);
                if(adopting) {
                    Stage="Pausing Amplifier and keeping your chats and settings";
                    AdoptExisting(python,root,env);
                }
                // The checked installation is usable from here. After its first
                // start it holds the person's chats and settings: a later setup
                // run opens this folder and never removes it.
                PrivateText(Path.Combine(root,Complete),Json.Serialize(new Dictionary<string,object>{{"schema",1},{"version",version},{"packaged",packaged}}));
                Installed=true;
                Stage="Adding Amplifier to the Start menu";
                Child(python,new[]{"-I","-B","-m","amplifier_web.windows_consumer","--root",root,"--integrate"},env);
                shortcut=ConsumerShortcut(python,root,"Launch Unified","");
                ConsumerShortcut(python,root,"Amplifier status"," --status");
                ConsumerShortcut(python,root,"Stop Amplifier"," --stop");
                ConsumerShortcut(python,root,"Remove Amplifier sign-in host"," --uninstall");
                Storage.Validate();
            }
            } catch(Exception error) {
                // Storage has released its pins. One fixed folder means that an
                // unfinished attempt must not block the next one: remove what this
                // run created, unless it already is a usable installation.
                FailedStage=Stage;
                bool recorded=!created || RecordFailure(root,error);
                if(created && !Installed && !File.Exists(Path.Combine(root,"consumer-adoption-operation.json"))) {
                    Stage="Removing the unfinished files";
                    try {
                        Need(recorded,"Setup failure details could not be saved.");
                        RemoveUnfinished(root); Aftermath="Setup removed the files of this unfinished attempt.";
                    }
                    catch(Exception) { Aftermath="Unfinished files remain in "+root+"."; }
                }
                else if(!Installed && File.Exists(Path.Combine(root,"consumer-adoption-operation.json"))) {
                    Aftermath="Amplifier may now be paused. Setup kept your existing chats and settings in their original folders, "+
                        "and kept the setup records. Reopen Setup and choose recovery before trying to install again.";
                }
                throw;
            }
            // Storage has released its pins. The verified archive is unpacked and
            // private-git.json records it; do not keep a second 118 MB copy.
            try {File.Delete(Path.Combine(root,"git.tar.bz2"));} catch(IOException) {} catch(UnauthorizedAccessException) {}
            // A finished installation must not keep the mark of unfinished work:
            // if its completion record were ever lost, setup must not remove it.
            try {File.Delete(Path.Combine(root,Started));} catch(IOException) {} catch(UnauthorizedAccessException) {}
            if(!adopting) {
                Stage="Starting Amplifier";
                Process.Start(AppStart(root));
            }
            return shortcut;
        }
        static DialogResult Say(string text, MessageBoxButtons buttons, MessageBoxIcon icon) {
            return MessageBox.Show(text,"Amplifier Setup",buttons,icon);
        }
        static void ShowStop(Exception error) {
            string[] text=Explain(error,FailedStage??Stage,Installed);
            Say("Setup did not finish.\n\nWhat happened:\n"+text[0]+"\n\nWhat to do:\n"+text[1]+
                (Installed?"":"\n\n"+Aftermath)+(Diagnostics==null?"":"\n\nDetails for support are in:\n"+Diagnostics),
                MessageBoxButtons.OK,MessageBoxIcon.Error);
        }
        static ProcessStartInfo AppStart(string root) {
            return new ProcessStartInfo(ConsumerPython(root,true),
                "-B -I -m amplifier_web.windows_consumer --root "+Quote(root)) {
                    UseShellExecute=true,WorkingDirectory=Path.Combine(root,"workspace")};
        }
        internal static bool AddEntries(string root) {
            // The Start-menu and Apps-list entries, added again by the
            // installation's own program. The pin covers only the start, as for
            // the app below: setup must not hold the folder and the folders above
            // it while that program runs. With its output read here, a failure is
            // an exit code and not a second message from that program.
            try {
                string python=ConsumerPython(root,false);
                var integrate=new ProcessStartInfo(python,
                    "-I -B -m amplifier_web.windows_consumer --root "+Quote(root)+" --integrate") {
                    UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,
                    WorkingDirectory=Path.Combine(root,"workspace")};
                Process entries;
                using(PinInstalled(root,python)) entries=Process.Start(integrate);
                using(entries) { entries.StandardOutput.ReadToEnd(); entries.WaitForExit(); return entries.ExitCode==0; }
            } catch(Exception) { return false; }
        }
        internal static Process StartApp(string root) {
            // The launcher, started. Null when Windows gave no process to wait
            // for. The pin covers only the start.
            var start=AppStart(root);
            using(PinInstalled(root,start.FileName)) return Process.Start(start);
        }
        internal static bool Emptied(string root) {
            // Whether setup's own look finds what an uninstall with the delete
            // choice leaves: a journal that records that choice, and none of the
            // person's data. The journal: at most 4096 bytes of UTF-8 with schema
            // 1 and a token of 32 lower-case hexadecimal digits, as uninstall's
            // own reader requires (windows_uninstall.pending), and the choice
            // "delete", which uninstall compares in its removal steps. A data
            // name counts as data when the look at its attributes shows a file
            // or a link, or when the listing of the folder shows anything in
            // it. Every doubt answers no: a journal that is missing, a link, too
            // large, not UTF-8 or not such a record, and a folder that Windows
            // does not list. These are separate steps on paths, and nothing is
            // held between them: a program of this account can replace an entry
            // between the look at its attributes and the read or the listing.
            // The answer only chooses a text.
            try {
                string journal=Path.Combine(root,Journal);
                if((File.GetAttributes(journal)&(FileAttributes.Directory|FileAttributes.ReparsePoint))!=0) return false;
                // At most one byte more than the limit is read. The file is opened
                // with every sharing mode: the step after exit of a removal deletes
                // the journal, and this look must not make that deletion fail.
                var bytes=new byte[4097]; int count=0, read;
                using(var file=new FileStream(journal,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete))
                    while(count<bytes.Length && (read=file.Read(bytes,count,bytes.Length-count))>0) count+=read;
                if(count>4096) return false;
                var record=Json.Deserialize<Dictionary<string,object>>(Utf8.GetString(bytes,0,count));
                object schema;
                if(record==null || !record.TryGetValue("schema",out schema) || !(schema is int) || (int)schema!=1) return false;
                string token=Text(record,"token");
                if(Text(record,"choice")!="delete" || !Regex.IsMatch(token,"\\A[0-9a-f]{32}\\z")) return false;
                foreach(string name in Data) {
                    string entry=Path.Combine(root,name);
                    FileAttributes kind;
                    try { kind=File.GetAttributes(entry); } catch(FileNotFoundException) { continue; }
                    // List the entry only when this look shows a folder that is no link.
                    if((kind&(FileAttributes.Directory|FileAttributes.ReparsePoint))!=FileAttributes.Directory ||
                        Directory.EnumerateFileSystemEntries(entry).Any()) return false;
                }
                return true;
            } catch(Exception) { return false; }
        }
        internal static string Signs(string root) {
            // What a second setup run looks for besides its own record, in
            // two looks. Each is one step on one path, and nothing is held
            // between them. Setup never writes or deletes these entries.
            // First: the attributes of the entry with the journal's name.
            // The entry is not opened and not read, and a link is not
            // followed. A file, a folder and a link all answer "removal":
            // the launcher does not open Amplifier when its look finds an
            // entry with that name (windows_uninstall.unfinished). Only
            // Windows' answer that no file has that name goes on to the
            // second look. Every other answer is "other".
            // Second: the attributes of the entry "app". A folder that is no
            // link answers "kept"; setup does not look into it. An uninstall
            // that deletes the folder writes its journal before it deletes
            // anything, and this folder is gone before the journal is. The
            // launcher uses the same two facts for its sentence on chats and
            // settings (_setup_again in amplifier_web/windows_consumer.py);
            // it also reads setup's completion record, and setup knows only
            // that record's name. Everything else, and every doubt, is
            // "other".
            // The answer chooses a text. With "removal" setup also starts no
            // launcher. Only with "kept" does a text say that Amplifier keeps
            // the person's chats and settings in the folder, or that they
            // are kept.
            try { File.GetAttributes(Path.Combine(root,Journal)); return "removal"; }
            catch(FileNotFoundException) {}
            catch(Exception) { return "other"; }
            try {
                return (File.GetAttributes(Path.Combine(root,"app"))&(FileAttributes.Directory|FileAttributes.ReparsePoint))==
                    FileAttributes.Directory?"kept":"other";
            } catch(Exception) { return "other"; }
        }
        internal static string Unopened(string root) {
            // The text for a folder that has setup's completion record and no
            // launcher program. Setup installs nothing there and deletes nothing.
            // Each statement is what setup found in this run, or what setup
            // does. None says anything about the folder's history: setup
            // knows only that a file with the name of its completion record
            // is there.
            // After an uninstall that deleted the person's data, the folder can
            // stay: it holds something that is not Amplifier's, or the last step
            // of the removal did not finish. The first text is for that
            // state. Its next step is to move or rename the folder, as at
            // setup's stop for a damaged folder, and not to delete it: the
            // folder can hold something of the person's that this look did
            // not see.
            // The second text is the only one that says that Amplifier
            // keeps the person's chats and settings in the folder (Signs:
            // "kept"). The third names no chats and no settings: the look
            // found an entry with the journal's name, or Windows gave that
            // look no answer, or the folder "app" is not there.
            if(Emptied(root)) return
                "Setup cannot install Amplifier yet. Setup found an installation record in this folder:\n"+root+"\n\n"+
                "Setup cannot find a program file that it needs to open Amplifier from that folder. "+
                "Setup found no chats or settings in the folder. "+
                "It does not change the folder, because the folder can hold files or folders that are not Amplifier's.\n\n"+
                "Move or rename that folder. Then run this setup file again.";
            if(Signs(root)=="kept") return
                "Amplifier is already installed in "+root+", but setup cannot open it. "+
                "Setup cannot find a program file that it needs to open Amplifier from that folder.\n\n"+
                "Keep that folder. Amplifier keeps your chats and settings in it. This version of setup cannot repair it.";
            return "Setup cannot open Amplifier. Setup found an installation record in this folder:\n"+root+"\n\n"+
                "Setup cannot find a program file that it needs to open Amplifier from that folder.\n\n"+
                "Keep that folder. Setup deletes nothing in it. This version of setup cannot repair it.";
        }
        internal static string Offer(bool listed, bool kept) {
            // The question of a second setup run when Signs did not answer
            // "removal". `kept`: it answered "kept".
            if(listed) return "Amplifier is already installed on this PC.\n\nSelect Yes to open it now.\n\n"+
                "You can also open it from the Start menu: Amplifier.";
            return "Amplifier is already installed on this PC, but setup did not find it in the Start menu.\n\n"+
                "Select Yes to add it to the Start menu again and start it now."+(kept?" Your chats and settings are kept.":"");
        }
        internal static string Unadded(bool kept) {
            // After a failed entries step, before the start. `kept` as in
            // Offer. "tries": the start comes after this message, Windows
            // can refuse it, and the launcher can refuse to open Amplifier.
            return "Setup could not add Amplifier to the Start menu. Setup tries to start Amplifier now.\n\n"+
                "To open it later, run this setup file again."+(kept?" Your chats and settings are kept.":"");
        }
        internal static string Removing(string root, bool listed) {
            // The first text for a folder with the launcher program in which
            // the look found an entry with the journal's name. The launcher does not open
            // Amplifier from such a folder, so setup does not start it. A
            // file with that name is no proof of an uninstall, so the text
            // says only that setup found the record. The step is the
            // launcher's own. With `listed` it is a message; without, it is
            // the question whether setup adds the entries again: after a
            // removal that stopped, the entries are what lets the person
            // uninstall again. The question says that setup tries: setup
            // does not know before the entries step whether it can add them.
            if(listed) return "Setup found an uninstall record in this folder:\n"+root+"\n\n"+
                "Amplifier does not open while that record is there. Setup did not start it.\n\n"+
                "To finish that uninstall, select Uninstall Amplifier in the Start menu or in the Windows Apps list.";
            return "Setup found an uninstall record in this folder:\n"+root+"\n\n"+
                "Amplifier does not open while that record is there. Setup does not start it. "+
                "Setup did not find Amplifier in the Start menu.\n\n"+
                "Select Yes, and setup tries to add Amplifier to the Start menu again, so that you can finish that uninstall from there.";
        }
        internal static string Unstarted(string root, bool added) {
            // The last text of that state, after the entries step. When the
            // entries could not be added and setup's look finds the journal
            // of a delete and none of the person's data (Emptied), setup
            // cannot finish that removal, and it has no entry to offer for
            // the launcher's step. Before its last message an uninstall with
            // the delete choice deletes the folder "workspace" with the
            // person's data, and AddEntries starts the entries program with
            // that folder as its working folder. It also deletes the records
            // that that program reads, when it can. An uninstall whose last
            // message is still open in another window can finish the
            // removal itself, so the text names that message first; until
            // the answer that uninstall runs from the folder, and Windows
            // refuses to move it. After the answer the uninstall's last
            // step holds the folder while it works, so the text says "a few
            // minutes later". Then the step is the one of the first text of
            // Unopened, to move or rename the folder, and never to delete
            // it.
            if(added) return "Setup added Amplifier to the Start menu. "+
                "Setup did not start Amplifier, because it found an uninstall record in this folder:\n"+root+"\n\n"+
                "To finish that uninstall, select Uninstall Amplifier in the Start menu.";
            if(Emptied(root)) return "Setup could not add Amplifier to the Start menu. "+
                "Setup did not start Amplifier, because it found an uninstall record in this folder:\n"+root+"\n\n"+
                "Setup found no chats or settings in the folder.\n\n"+
                "If another Amplifier message is open, answer it first. "+
                "If the folder is still there a few minutes later, move or rename it. Then run this setup file again.";
            return "Setup could not add Amplifier to the Start menu. "+
                "Setup did not start Amplifier, because it found an uninstall record in this folder:\n"+root+"\n\n"+
                "Restart Windows. Then run this setup file again.";
        }
        static bool OffersPackagedUpgrade(string root) {
            var plan=ConsumerSelection(NativePins.ConsumerPlan);
            if(Text(plan,"kind")!="windows-consumer-packaged") return false;
            using(var owned=Existing(root)) {
                string receipt=Path.Combine(root,"consumer-install.json");
                owned.HoldFile(receipt,false);
                Need(new FileInfo(receipt).Length<=1048576,"Consumer receipt exceeds limit.");
                var installed=Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(receipt,Utf8));
                string journal=Path.Combine(root,"app","config","services","launcher-refresh-journal.json");
                if(File.Exists(journal)) {
                    owned.HoldFile(journal,false);
                    Need(new FileInfo(journal).Length<=1048576,"Launcher journal exceeds limit.");
                    var pending=Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(journal,Utf8));
                    object done;
                    if(!pending.TryGetValue("done",out done) || !(done is bool) || !(bool)done) {
                        Need(pending.ContainsKey("schema") && pending["schema"] is int && (int)pending["schema"]==2 &&
                            Text(pending,"kind")=="packaged-upgrade" && Text(pending,"root")==root,
                            "Another launcher operation needs recovery.");
                        string selection=Path.Combine(root,"consumer-upgrade-selection.json");owned.HoldFile(selection,false);
                        Need(File.ReadAllBytes(selection).SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan)) &&
                            Hash(selection)==Text(pending,"selectionSha256"),"Another packaged upgrade is pending.");
                        return true; // Same Python owner observes/reconciles its pending effects first.
                    }
                }
                return Text(installed,"kind")=="windows-consumer-preview";
            }
        }
        // This fixed setup-authored program runs in the installed old/new Python,
        // never the stage being removed. Its removal owners already ship in .6.
        internal const string MaintenanceCleanupCode=@"
def cleanup(root_text, journal_sha, selection_sha):
    import hashlib, json, os, re, sys
    from contextlib import ExitStack
    from pathlib import Path
    from amplifier_web import windows_files as files, windows_removal as removal
    from amplifier_web import windows_launcher_refresh as refresh, windows_uninstall as uninstall
    from amplifier_web import windows_consumer_payload as payload, windows_consumer_paths as paths
    from amplifier_web.windows_consumer import _one_at_a_time
    root = files.address(root_text)
    prefix = payload.prefix(root)
    if (os.name != 'nt' or files.address(sys.executable) != prefix / 'python.exe'
            or not Path(payload.__file__).resolve().is_relative_to(prefix.resolve())
            or not re.fullmatch('[a-f0-9]{64}', selection_sha)
            or journal_sha != 'absent' and not re.fullmatch('[a-f0-9]{64}', journal_sha)):
        raise ValueError('Installed cleanup binding refused')
    home = paths.home(root)
    if paths.from_home(home) != root:
        raise ValueError('Installation data binding changed')
    with _one_at_a_time(root), refresh._lock(home), ExitStack() as pins:
        if uninstall.unfinished(root):
            raise ValueError('Uninstall is unfinished')
        owner = refresh.TaskService(home)
        if Path(owner.launcher) != prefix or owner.handoff_in_flight():
            raise ValueError('The installation is changing')
        request = refresh.read_json(home, refresh.REQUEST)
        if request and request.get('status') == 'open':
            raise ValueError('Launcher maintenance is unfinished')
        payload.qualification(root, payload.read(root))
        services = pins.enter_context(files.directory(home / 'config/services', owned_root=home, create=False))
        try:
            raw = services.read_private(refresh.JOURNAL, limit=1048576)
        except FileNotFoundError:
            raw = None
        journal_remove = None
        if journal_sha == 'absent':
            if raw is not None:
                raise ValueError('Another maintenance journal is present')
        else:
            if raw is None or hashlib.sha256(raw).hexdigest() != journal_sha:
                raise ValueError('The completed maintenance journal changed')
            journal = json.loads(raw)
            expected = {'root': str(root), 'selection': str(root / 'new.json'),
                        'payload': str(root / 'new'), 'selectionSha256': selection_sha}
            if (type(journal.get('schema')) is not int or journal['schema'] != 1
                    or journal.get('done') is not True or journal.get('packaged') is not True
                    or journal.get('setup') != expected or journal.get('root') != str(root)
                    or journal.get('prefix') != str(prefix) or journal.get('registration') != owner.registration
                    or journal.get('result') not in ('refreshed', 'rolled-back', 'unchanged')):
                raise ValueError('No settled Setup operation owns these files')
            if journal.get('result') == 'refreshed' and journal.get('setupBaseline') is not None:
                from amplifier_web.windows_consumer_upgrade import _maintenance_journal
                _maintenance_journal(root, expected, journal)
                refresh._retain_for_cleanup(home, Path(journal['previous']), proof=journal['setupBaseline'])
            journal_remove = pins.enter_context(services.removal_private(refresh.JOURNAL, journal_sha))
        root_pin = pins.enter_context(files.directory(root, owned_root=root, create=False))
        with removal.folder(root) as folder:
            names = folder.names()
            wanted = ('new', 'new.zip', 'new.json')
            if any(name not in wanted and removal.same_name(name) in {removal.same_name(n) for n in wanted}
                   for name in names):
                raise ValueError('Maintenance names changed spelling')
            selection_remove = None
            if 'new.json' in names:
                selection_remove = pins.enter_context(root_pin.removal_private('new.json', selection_sha))
            elif journal_remove is None or 'new' in names or 'new.zip' in names:
                raise ValueError('Staged files have no selected owner')
            result = folder.remove(['new', 'new.zip'])
            if result['leftCount'] or any(name in folder.names() for name in ('new', 'new.zip')):
                raise ValueError('Some update files are still in use; run Setup again')
            if selection_remove is not None:
                selection_remove()
            if journal_remove is not None:
                journal_remove()
        return {'ok': True, 'cleaned': True, 'started': False}
if __name__ == '__main__':
    import json, sys
    print(json.dumps(cleanup(*sys.argv[1:])))
";
        internal sealed class PackagedMaintenance {
            internal readonly string Payload;
            internal readonly bool CleanupOnly, Retry;
            internal readonly string OperationSha, SelectionSha;
            internal bool Recovery { get {return Payload!=null && !CleanupOnly && !Retry;} }
            internal PackagedMaintenance(string payload, bool cleanupOnly=false, string journalSha=null, string selectionSha=null,
                    bool retry=false) {
                Payload=payload;CleanupOnly=cleanupOnly;OperationSha=journalSha;SelectionSha=selectionSha;Retry=retry;
            }
        }
        internal static Dictionary<string,object> PrivateObject(InstallStorage owned, string path) {
            // Nested service records need their private parents pinned too.
            owned.TrustExecutable(path);
            owned.HoldFile(path,false);
            Need(new FileInfo(path).Length<=1048576,"Private setup record exceeds limit.");
            var value=Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(path,Utf8));
            Need(value!=null,"Private setup record is invalid.");
            return value;
        }
        static bool SameTextFields(Dictionary<string,object> left, Dictionary<string,object> right, string[] names) {
            return left.Count==names.Length && right.Count==names.Length && names.All(name=>Text(left,name)==Text(right,name));
        }
        static bool Flag(Dictionary<string,object> value, string name, bool expected) {
            object actual;
            return value!=null && value.TryGetValue(name,out actual) && actual is bool && (bool)actual==expected;
        }
        internal static bool PackagedSelectionNeedsUpdate(Dictionary<string,object> installed, Dictionary<string,object> selected) {
            Need(Text(installed,"kind")=="windows-consumer-packaged" && installed["schema"] is int &&
                (int)installed["schema"]==2,"The installed package record is invalid.");
            Version previous=null, next=null;
            Need(Regex.IsMatch(Text(installed,"version"),@"\A\d+\.\d+\.\d+\z") &&
                Regex.IsMatch(Text(installed,"revision"),@"\A[a-f0-9]{40}\z") &&
                Version.TryParse(Text(installed,"version"),out previous),"The installed version is invalid.");
            Need(Version.TryParse(Text(selected,"version"),out next),"The selected version is invalid.");
            // An older setup only opens the newer installation. Reinstalling
            // the same release is an explicit repair with the exact identity.
            int comparison=previous.CompareTo(next);
            if(comparison==0) Need(Text(installed,"revision")==Text(selected,"source") &&
                SameTextFields(Object(installed,"delivery"),Object(selected,"delivery"),
                    new[]{"url","sha256","manifestSha256","target"}),"The same installed version has a different package identity.");
            return comparison<=0;
        }
        internal static string MaintenancePayload(string root, string payload) {
            Need(payload==Path.Combine(root,"new"),"The saved maintenance package belongs to another folder.");
            return payload;
        }
        internal static void ClaimMaintenanceSelection(InstallStorage owned, string root, byte[] selected) {
            string selection=Path.Combine(root,"new.json");
            if(File.Exists(selection)) {
                owned.HoldFile(selection,false);
                Need(new FileInfo(selection).Length<=262144 && File.ReadAllBytes(selection).SequenceEqual(selected),
                    "Another Amplifier update is already staged in this folder.");
                return;
            }
            Need(!Directory.Exists(selection) && !Directory.Exists(Path.Combine(root,"new")) &&
                !File.Exists(Path.Combine(root,"new")) && !File.Exists(Path.Combine(root,"new.zip")) &&
                !Directory.Exists(Path.Combine(root,"new.zip")),"Existing update files have no matching setup selection.");
            // CREATE_NEW establishes custody before download or extraction.
            // Never replace a different selection or adopt unbound stage files.
            using(var output=owned.CreateFile(selection)) {output.Write(selected,0,selected.Length);output.Flush(true);}
            owned.HoldFile(selection,false);
        }
        static string MaintenanceHome(string root, Dictionary<string,object> installed, InstallStorage owned) {
            if(!installed.ContainsKey("paths") && !installed.ContainsKey("adoption")) return Path.Combine(root,"app");
            // Read the existing adoption binding, never infer another data home.
            // The Python owner validates it again before Stop or replacement.
            string identity=Path.Combine(root,"consumer-adoption.json");
            var record=PrivateObject(owned,identity);
            var adoption=Object(installed,"adoption");
            Need(adoption.Count==1 && Hash(identity)==Text(adoption,"identitySha256") &&
                record["schemaVersion"] is int && (int)record["schemaVersion"]==1 && Text(record,"root")==root &&
                SameTextFields(Object(record,"paths"),Object(installed,"paths"),new[]{"home","shared","ownership","workspace"}),
                "The preserved installation identity changed.");
            string home=Text(Object(record,"paths"),"home");
            Need(Path.IsPathRooted(home) && Path.GetFullPath(home)==home && home!=root &&
                !home.StartsWith(root+"\\",StringComparison.OrdinalIgnoreCase) &&
                !root.StartsWith(home+"\\",StringComparison.OrdinalIgnoreCase),"The preserved data folder is invalid.");
            using(var data=Existing(home)) {
                var binding=PrivateObject(data,Path.Combine(home,"config","consumer-installation.json"));
                Need(binding.Count==3 && binding["schemaVersion"] is int && (int)binding["schemaVersion"]==1 &&
                    Text(binding,"root")==root && Text(binding,"identitySha256")==Text(adoption,"identitySha256"),
                    "The preserved data folder belongs to another installation.");
            }
            return home;
        }
        static PackagedMaintenance PackagedMaintenanceOffer(string root) {
            var plan=ConsumerSelection(NativePins.ConsumerPlan);
            if(Text(plan,"kind")!="windows-consumer-packaged") return null;
            using(var owned=Existing(root)) {
                var installed=PrivateObject(owned,Path.Combine(root,"consumer-install.json"));
                if(Text(installed,"kind")!="windows-consumer-packaged") return null;
                string home=MaintenanceHome(root,installed,owned);
                using(var data=Existing(home)) {
                    string journal=Path.Combine(home,"config","services","launcher-refresh-journal.json");
                    if(File.Exists(journal)) {
                        var pending=PrivateObject(data,journal);
                        object done;
                        if(Flag(pending,"done",true) && pending.ContainsKey("setup")) {
                            var setup=Object(pending,"setup");
                            string payload=MaintenancePayload(root,Text(setup,"payload"));
                            string selection=payload+".json", digest=Text(setup,"selectionSha256");
                            Need(pending["schema"] is int && (int)pending["schema"]==1 && Flag(pending,"packaged",true) &&
                                setup.Count==4 && Text(setup,"root")==root && Text(setup,"selection")==selection &&
                                Regex.IsMatch(digest,@"\A[a-f0-9]{64}\z"),"The completed update record is invalid.");
                            if(File.Exists(selection)) {owned.HoldFile(selection,false);CheckHash(selection,digest);}
                            else Need(!Directory.Exists(selection) && !Directory.Exists(payload) && !File.Exists(payload) &&
                                !Directory.Exists(payload+".zip") && !File.Exists(payload+".zip"),
                                "The completed update files have no selected owner.");
                            bool retry=(Text(pending,"result")=="rolled-back" || Text(pending,"result")=="unchanged") &&
                                Directory.Exists(payload) && File.Exists(payload+".zip") && File.Exists(selection) &&
                                File.ReadAllBytes(selection).SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan));
                            return new PackagedMaintenance(payload,!retry,Hash(journal),digest,retry);
                        }
                        if(!pending.TryGetValue("done",out done) || !(done is bool) || !(bool)done) {
                            Need(pending["schema"] is int && (int)pending["schema"]==1 &&
                                pending.ContainsKey("packaged") && pending["packaged"] is bool && (bool)pending["packaged"],
                                "Another launcher operation needs recovery.");
                            var setup=Object(pending,"setup");
                            string payload=MaintenancePayload(root,Text(setup,"payload"));
                            string selection=payload+".json";
                            Need(setup.Count==4 && Text(setup,"root")==root && Text(setup,"selection")==selection,
                                "Another packaged maintenance operation needs recovery.");
                            owned.HoldFile(selection,false);
                            Need(new FileInfo(selection).Length<=262144 &&
                                Hash(selection)==Text(setup,"selectionSha256") &&
                                File.ReadAllBytes(selection).SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan)),
                                "Use the same setup file to recover this update.");
                            return new PackagedMaintenance(payload,false,Hash(journal),Text(setup,"selectionSha256"));
                        }
                    }
                }
                string stagedSelection=Path.Combine(root,"new.json");
                if(File.Exists(stagedSelection) || Directory.Exists(stagedSelection) ||
                        File.Exists(Path.Combine(root,"new")) || Directory.Exists(Path.Combine(root,"new")) ||
                        File.Exists(Path.Combine(root,"new.zip")) || Directory.Exists(Path.Combine(root,"new.zip"))) {
                    owned.HoldFile(stagedSelection,false);
                    Need(new FileInfo(stagedSelection).Length<=262144 &&
                        File.ReadAllBytes(stagedSelection).SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan)),
                        "Use the original setup file to finish clearing its unfinished download.");
                    return new PackagedMaintenance(Path.Combine(root,"new"),true,"absent",Hash(stagedSelection));
                }
                return PackagedSelectionNeedsUpdate(installed,plan)?new PackagedMaintenance(null):null;
            }
        }
        static bool SameMaintenance(PackagedMaintenance left, PackagedMaintenance right) {
            return left!=null && right!=null && left.Payload==right.Payload && left.CleanupOnly==right.CleanupOnly && left.Retry==right.Retry &&
                left.OperationSha==right.OperationSha && left.SelectionSha==right.SelectionSha;
        }
        static void CleanupMaintenance(string root, PackagedMaintenance offered) {
            Need(offered.CleanupOnly && SameMaintenance(PackagedMaintenanceOffer(root),offered),
                "The maintenance cleanup changed; check it again.");
            using(Storage=Existing(root)) {
                string attempt=Guid.NewGuid().ToString("N");
                LogPath=Path.Combine(root,"upgrade-"+attempt+".log");PrivateText(LogPath,"");
                ChildPrefix="upgrade-"+attempt+"-child-";
                string python=ConsumerPython(root,false);
                var environment=EnvironmentFor(Path.Combine(root,"uv","uv.exe"),Path.Combine(root,"git","cmd","git.exe"));
                Stage="Finishing the previous setup";
                Need(Marked(root)=="installed","The folder is not a finished installation.");
                // Child pins this installed executable through the existing
                // Storage owner; no staged files remain pinned by Setup.
                var result=Json.Deserialize<Dictionary<string,object>>(Child(python,
                    new[]{"-B","-I","-c",MaintenanceCleanupCode,root,offered.OperationSha,offered.SelectionSha},environment));
                Need(Flag(result,"ok",true) && Flag(result,"cleaned",true) && Flag(result,"started",false),
                    "The installation did not confirm removal of its temporary update files.");
                Storage.Validate();
            }
        }
        static Dictionary<string,object> MaintainPackaged(string root, PackagedMaintenance offered) {
            // Consent does not retain stale discovery authority. Recheck before
            // staging, then the admitted Python owner checks again before effects.
            var current=PackagedMaintenanceOffer(root);
            Need(!offered.CleanupOnly && SameMaintenance(current,offered),"The installation changed; check it again.");
            var plan=ConsumerSelection(NativePins.ConsumerPlan);
            var delivery=Object(plan,"delivery");
            Dictionary<string,string> environment;
            using(Storage=Existing(root)) {
                environment=EnvironmentFor(Path.Combine(root,"uv","uv.exe"),Path.Combine(root,"git","cmd","git.exe"));
            }
            // Keep the stage shorter than root/host, preserving the installed
            // package's ordinary 240-character path budget on every account.
            string payload=offered.Payload??Path.Combine(root,"new");
            MaintenancePayload(root,payload);
            string selection=payload+".json", archive=payload+".zip";
            // Root/host and installed receipts are deliberately not pinned here:
            // the canonical transaction must replace them and roll them back.
            bool childStarted=false;
            try {
            using(Storage=Existing(root)) {
                ClaimMaintenanceSelection(Storage,root,Convert.FromBase64String(NativePins.ConsumerPlan));
                string attempt=Guid.NewGuid().ToString("N");
                LogPath=Path.Combine(Storage.Root,"upgrade-"+attempt+".log");PrivateText(LogPath,"");
                ChildPrefix="upgrade-"+attempt+"-child-";
                if(!offered.Recovery && !Directory.Exists(payload)) {
                    Need(!File.Exists(payload),"The saved update payload is not a folder.");
                    Stage="Downloading the Amplifier update";
                    if(!File.Exists(archive)) {
                        string included=Path.Combine(Path.GetDirectoryName(System.Reflection.Assembly.GetExecutingAssembly().Location),"host.zip");
                        CopyOrDownload(File.Exists(included)?included:Text(delivery,"url"),archive,8589934592L);
                    }
                    Storage.HoldFile(archive,false);
                    CheckHash(archive,Text(delivery,"sha256"));
                    Need(new FileInfo(archive).Length==Convert.ToInt64(plan["bytes"]),"Complete host size differs.");
                    Stage="Unpacking the Amplifier update";
                    Extract(archive,payload,200001,8589934592L,true);
                }
                string manifest=Path.Combine(payload,"bundle.json");
                using(var staged=Existing(payload)) {
                    staged.HoldFile(manifest,false);CheckHash(manifest,Text(delivery,"manifestSha256"));
                    staged.Validate();
                }
                if(offered.Recovery || offered.Retry) {
                    Storage.HoldFile(archive,false);CheckHash(archive,Text(delivery,"sha256"));
                    Need(new FileInfo(archive).Length==Convert.ToInt64(plan["bytes"]),"Complete host size differs.");
                    Stage="Checking the saved Amplifier package";
                    CheckExtracted(archive,payload,200001,8589934592L);
                }
                string python=Path.Combine(payload,"python","python.exe");
                var arguments=new[]{"-B","-I","-m","amplifier_web.windows_consumer_upgrade",
                    "--root",root,"--selection",selection,"--payload",payload};
                if(offered.Retry) arguments=arguments.Concat(new[]{"--retry-completed",offered.OperationSha,
                    "--retry-evidence",Path.Combine(root,"upgrade-"+attempt+"-previous.json")}).ToArray();
                if(!offered.Recovery) {
                    Stage="Stopping Amplifier and keeping your work";
                    childStarted=true;
                    var stopped=Json.Deserialize<Dictionary<string,object>>(Child(python,
                        arguments.Concat(new[]{"--stop-for-maintenance"}).ToArray(),environment));
                    Need(Flag(stopped,"ok",true) && Flag(stopped,"stopped",true) && Flag(stopped,"started",false) &&
                        Flag(stopped,"stopPreserved",true),
                        "Amplifier did not confirm that it stopped.");
                }
                Stage=offered.Recovery?"Recovering the previous Amplifier update":"Updating Amplifier and keeping your chats";
                childStarted=true;
                // This authenticated child replaces host and the private receipts
                // directly inside root. Keep its identity/ACL and no-DELETE pin,
                // sharing WRITE only here until this Storage context ends. The
                // staged program, archive, selection and other pins stay strict.
                Storage.EnableToolWrites(root);
                var result=Json.Deserialize<Dictionary<string,object>>(Child(python,arguments,environment));
                Need(Flag(result,"ok",true) && result.ContainsKey("committed") && result["committed"] is bool &&
                    Flag(result,"started",false) && Flag(result,"stopPreserved",true),
                    "The installation owner did not confirm its result.");
                bool committed=(bool)result["committed"];
                Need(committed?Text(result,"version")==Text(plan,"version") && Text(result,"revision")==Text(plan,"source") &&
                    Flag(result,"dataPreserved",true) && Flag(result,"running",false) && Flag(result,"ready",false):
                    result.ContainsKey("recovered") && result["recovered"] is bool && (bool)result["recovered"],
                    "The installation owner did not confirm this update or recovery.");
                Storage.Validate();
                return result;
            }
            } catch {
                // No staged program was started. The same fixed owner can clear
                // this invocation's download/extraction after all pins close.
                // An unknown child outcome never authorizes cleanup here.
                if(!childStarted) {
                    try {
                        var cleanup=PackagedMaintenanceOffer(root);
                        if(cleanup!=null && cleanup.CleanupOnly && cleanup.OperationSha=="absent")
                            CleanupMaintenance(root,cleanup);
                    } catch { /* Retain the exact selection and refuse a replay. */ }
                }
                throw;
            }
        }
        static int PackagedMaintenanceWindow(string root, PackagedMaintenance offered) {
            string question=offered.CleanupOnly?
                "Finish clearing the previous setup's temporary files?\n\nYour installed app, chats and settings will stay as they are. Setup will not start or update Amplifier.":offered.Recovery?
                "Recover the unfinished Amplifier update?\n\nSetup will check its saved result and leave Amplifier stopped. It will not start another update.":
                "Update or repair Amplifier and keep your chats and settings?\n\nSetup will stop Amplifier before replacing its program files. You can start it again when the update finishes.";
            if(Say(question,MessageBoxButtons.YesNo,MessageBoxIcon.Information)!=DialogResult.Yes) return 0;
            Aftermath="Your chats and settings were not replaced. Keep this setup file to check or recover this update.";
            Dictionary<string,object> outcome=null;bool settled=false;
            using(var form=new Form {Text="Amplifier Setup",ClientSize=new Size(540,140),
                FormBorderStyle=FormBorderStyle.FixedDialog,MaximizeBox=false,MinimizeBox=false}) {
                Stage="Preparing the Amplifier update";
                var label=new Label {Left=20,Top=20,Width=500,Height=55,Text=Stage+"..."};
                var bar=new ProgressBar {Left=20,Top=85,Width=500,Style=ProgressBarStyle.Marquee};
                form.Controls.Add(label);form.Controls.Add(bar);
                var timer=new System.Windows.Forms.Timer {Interval=250};
                timer.Tick+=(sender,e)=>{label.Text=Stage+"...\n\nKeep this window open.";};
                form.FormClosing+=(sender,e)=>{if(!settled)e.Cancel=true;};
                form.Shown+=async(sender,e)=>{
                    timer.Start();
                    try {outcome=await Task.Run(()=>{
                        if(offered.CleanupOnly) {
                            CleanupMaintenance(root,offered);
                            return new Dictionary<string,object>{{"cleaned",true}};
                        }
                        var result=MaintainPackaged(root,offered);
                        var cleanup=PackagedMaintenanceOffer(root);
                        if(cleanup!=null && cleanup.Retry && !Flag(result,"committed",true)) return result;
                        Need(cleanup!=null && cleanup.CleanupOnly && cleanup.OperationSha!="absent",
                            "The completed update did not leave its cleanup record.");
                        CleanupMaintenance(root,cleanup);
                        return result;
                    });}
                    catch(Exception error) {FailedStage=Stage;RecordFailure(root,error);ShowStop(error);}
                    finally {settled=true;timer.Stop();form.Close();}
                };
                Application.Run(form);timer.Dispose();
            }
            if(outcome==null) return 1;
            if(offered.CleanupOnly) {
                Say("Setup cleared its temporary files. It did not start or update Amplifier.\n\nRun setup again when you are ready to continue.",
                    MessageBoxButtons.OK,MessageBoxIcon.Information);
                return 0;
            }
            if(!(bool)outcome["committed"]) {
                Say("Setup recovered the previous update and left Amplifier stopped.\n\nNo new update was started. Run this setup file again when you are ready to update.",
                    MessageBoxButtons.OK,MessageBoxIcon.Information);
                return 0;
            }
            if(Say("Amplifier was updated. Your chats and settings were preserved.\n\nStart Amplifier now?",
                MessageBoxButtons.YesNo,MessageBoxIcon.Information)!=DialogResult.Yes) return 0;
            return SecondRun(root,Listed(root),true,true);
        }
        static void UpgradeConsumer(string root) {
            var plan=ConsumerSelection(NativePins.ConsumerPlan);
            Need(Text(plan,"kind")=="windows-consumer-packaged","Complete host upgrade required.");
            var delivery=Object(plan,"delivery");
            byte[] selected=Convert.FromBase64String(NativePins.ConsumerPlan);
            string selection=Path.Combine(root,"consumer-upgrade-selection.json");
            string host=Path.Combine(root,"host"),archive=Path.Combine(root,"host.zip");
            string command=Path.Combine(root,"bin","amplifier-unified.exe");
            using(Storage=Existing(root)) {
                Stage="Preparing the Amplifier update";
                // Existing files remain intact. Only the exact same compiled
                // selection may resume; Python owns its stopped-service journal.
                if(File.Exists(selection)) {
                    Storage.HoldFile(selection,false);
                    Need(File.ReadAllBytes(selection).SequenceEqual(selected),"Another packaged upgrade is already staged.");
                } else {
                    Need(!Directory.Exists(host) && !File.Exists(host),"Existing host payload has no upgrade selection.");
                    PrivateText(selection,Utf8.GetString(selected));
                }
                if(!Directory.Exists(host)) {
                    Need(!File.Exists(host),"Host payload path is not a folder.");
                    if(!File.Exists(archive)) {
                        string included=Path.Combine(Path.GetDirectoryName(System.Reflection.Assembly.GetExecutingAssembly().Location),"host.zip");
                        CopyOrDownload(File.Exists(included)?included:Text(delivery,"url"),archive,8589934592L);
                    }
                    Storage.HoldFile(archive,false);
                    CheckHash(archive,Text(delivery,"sha256"));
                    Need(new FileInfo(archive).Length==Convert.ToInt64(plan["bytes"]),"Complete host size differs.");
                    Extract(archive,host,200001,8589934592L,true);
                } else Storage.EnsureDirectory(host);
                string manifest=Path.Combine(host,"bundle.json");
                Storage.HoldFile(manifest,false);
                CheckHash(manifest,Text(delivery,"manifestSha256"));
                Storage.EnsureDirectory(Path.Combine(root,"bin"));
                byte[] bytes=Convert.FromBase64String(NativePins.ConsumerCommand);
                if(File.Exists(command)) {
                    Storage.HoldFile(command,false);
                    Need(File.ReadAllBytes(command).SequenceEqual(bytes),"Existing native command differs from this upgrade.");
                } else {
                    using(var output=Storage.CreateFile(command)) {output.Write(bytes,0,bytes.Length);output.Flush(true);}
                    Storage.HoldFile(command,false);
                }
                // Keep the canonical existing helpers. Python checks the old receipt
                // and task; a pending receipt intentionally contains no helper fields.
                var env=EnvironmentFor(Path.Combine(root,"uv","uv.exe"),Path.Combine(root,"git","cmd","git.exe"));
                env["AMPLIFIER_SOURCE_STORE"]=Path.Combine(root,Directory.Exists(Path.Combine(root,EarlierSourceStore))?EarlierSourceStore:SourceStore);
                string attempt=Guid.NewGuid().ToString("N");
                LogPath=Path.Combine(root,"upgrade-"+attempt+".log");PrivateText(LogPath,"");
                ChildPrefix="upgrade-"+attempt+"-child-";
                Stage="Updating the stopped Amplifier installation";
                string python=Path.Combine(host,"python","python.exe");
                var result=Json.Deserialize<Dictionary<string,object>>(Child(python,new[]{"-B","-I","-m",
                    "amplifier_web.windows_consumer_upgrade","--root",root,"--selection",selection},env));
                Need(result!=null && result.ContainsKey("ok") && result["ok"] is bool && (bool)result["ok"] &&
                    result.ContainsKey("committed") && result["committed"] is bool && (bool)result["committed"] &&
                    Text(result,"version")==Text(plan,"version") && Text(result,"revision")==Text(plan,"source"),
                    "The installation owner did not confirm the upgrade.");
                Storage.Validate();
            }
        }
        static int UpgradeWindow(string root) {
            if(Say("Update this Amplifier installation and keep its chats and settings?\n\n"+
                "First use Stop Amplifier in the Start menu and wait for your work to stop. "+
                "Setup will use the complete application package and reopen Amplifier after the update.",
                MessageBoxButtons.YesNo,MessageBoxIcon.Information)!=DialogResult.Yes) return 0;
            int result=1;bool settled=false;
            using(var form=new Form {Text="Amplifier Setup",ClientSize=new Size(540,140),
                FormBorderStyle=FormBorderStyle.FixedDialog,MaximizeBox=false,MinimizeBox=false}) {
                var label=new Label {Left=20,Top=20,Width=500,Height=55,Text="Preparing the Amplifier update..."};
                var bar=new ProgressBar {Left=20,Top=85,Width=500,Style=ProgressBarStyle.Marquee};
                form.Controls.Add(label);form.Controls.Add(bar);
                var timer=new System.Windows.Forms.Timer {Interval=250};
                timer.Tick+=(sender,e)=>{label.Text=Stage+"...\n\nKeep this window open.";};
                form.FormClosing+=(sender,e)=>{if(!settled)e.Cancel=true;};
                form.Shown+=async(sender,e)=>{
                    timer.Start();
                    try {await Task.Run(()=>UpgradeConsumer(root));result=0;}
                    catch(Exception error) {FailedStage=Stage;RecordFailure(root,error);ShowStop(error);}
                    finally {settled=true;timer.Stop();form.Close();}
                };
                Application.Run(form);timer.Dispose();
            }
            return result==0?SecondRun(root,false,true,false):result;
        }
        internal static bool Listed(string root) {
            // True only when the entry record says so and the Start-menu entry
            // exists. False after the person removed Amplifier in the Windows
            // Apps list; also when that removal could not write its record.
            try {
                var receipt=Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(Path.Combine(root,"consumer-shell.json")));
                return receipt!=null && Text(receipt,"status")=="installed" &&
                    (File.Exists(Path.Combine(Text(receipt,"folder"),"Amplifier.lnk")) ||
                     File.Exists(Path.Combine(Text(receipt,"folder"),"Amplifier Unified.lnk")));
            } catch(Exception) { return false; }
        }
        static int OpenInstalled(string root) {
            // A second setup run adds missing Start-menu and Apps-list entries
            // again and starts the app. It never installs again and never removes
            // anything. When its look finds an entry with the journal's name
            // it does not start the app: the launcher would refuse.
            if(!File.Exists(AppStart(root).FileName)) {
                Say(Unopened(root),MessageBoxButtons.OK,MessageBoxIcon.Warning);
                return 1;
            }
            bool listed=Listed(root);
            // The two looks that choose the texts from here on. Setup looks
            // once, before its first message of this run.
            string signs=Signs(root);
            if(signs=="removal") {
                if(listed) { Say(Removing(root,true),MessageBoxButtons.OK,MessageBoxIcon.Warning); return 1; }
                if(Say(Removing(root,false),MessageBoxButtons.YesNo,MessageBoxIcon.Warning)!=DialogResult.Yes) return 0;
                bool added=SecondRun(root,false,false,false)==0;
                Say(Unstarted(root,added),MessageBoxButtons.OK,added?MessageBoxIcon.Information:MessageBoxIcon.Warning);
                return 1;
            }
            if(Say(Offer(listed,signs=="kept"),MessageBoxButtons.YesNo,MessageBoxIcon.Information)!=DialogResult.Yes) return 0;
            return SecondRun(root,listed,true,signs=="kept");
        }
        internal static int SecondRun(string root, bool listed, bool start, bool kept) {
            // `start`: false when setup's look found an entry with the
            // journal's name. Setup then adds the entries only, shows no
            // message box here (its progress window is shown) and starts
            // nothing; the result is 0 when the entries exist.
            // The person sees that setup works: a start can take minutes, and
            // the launcher has no window of its own.
            Stage=listed?"Starting Amplifier (this can take a few minutes)":"Adding Amplifier to the Start menu";
            using(var form=new Form {Text="Amplifier Setup",ClientSize=new Size(540,140),
                FormBorderStyle=FormBorderStyle.FixedDialog,MaximizeBox=false,MinimizeBox=false}) {
                var label=new Label {Left=20,Top=20,Width=500,Height=55,Text=Stage+"...\n\nKeep this window open."};
                var bar=new ProgressBar {Left=20,Top=85,Width=500,Style=ProgressBarStyle.Marquee};
                form.Controls.Add(label);form.Controls.Add(bar);
                var timer=new System.Windows.Forms.Timer {Interval=250};
                // With a start, the result is 0 only when the entries exist and
                // setup saw the launcher finish. The launcher does not need setup: once it
                // runs, the person can close this window and Amplifier goes on.
                // Setup did not see the outcome then, and its result stays 1.
                // The timer sees the launcher's end, so that nothing still waits
                // when the window is closed.
                int result=1;bool settled=false,waiting=false;Process app=null;
                timer.Tick+=(sender,e)=>{
                    label.Text=Stage+"...\n\n"+(waiting?"You can close this window. Amplifier goes on.":"Keep this window open.");
                    if(waiting && !settled && app.HasExited) {
                        result=app.ExitCode==0 && listed?0:1;
                        settled=true;timer.Stop();form.Close();
                    }
                };
                form.FormClosing+=(sender,e)=>{if(!settled && !waiting)e.Cancel=true;};
                form.Shown+=async(sender,e)=>{
                    timer.Start();
                    bool started=false;
                    try {
                        if(!listed) {
                            listed=await Task.Run(()=>AddEntries(root));
                            // Not a reason to keep the person from the app: it
                            // starts, as it did before this step existed.
                            if(!listed && start) Say(Unadded(kept),MessageBoxButtons.OK,MessageBoxIcon.Warning);
                        }
                        if(start) {
                            Stage="Starting Amplifier (this can take a few minutes)";
                            app=await Task.Run(()=>StartApp(root));
                            started=true;
                        }
                    } catch(Exception) {}
                    // The launcher runs. It shows its own messages.
                    if(started && app!=null) { waiting=true; return; }
                    if(start && !started) Say("Setup could not start Amplifier.\n\n"+(listed
                        ? "Open it from the Start menu: Amplifier."
                        : "Restart Windows. Then run this setup file again."),
                        MessageBoxButtons.OK,MessageBoxIcon.Warning);
                    else result=listed?0:1;  // No start was asked for, or Windows gave no process to wait for.
                    settled=true;timer.Stop();form.Close();
                };
                Application.Run(form);timer.Dispose();return result;
            }
        }
        static int ConsumerWindow() {
            Application.EnableVisualStyles();
            // One setup per Windows account, across its sign-in sessions. A lock
            // that cannot be read counts as held: two setups must never work in
            // the one folder at the same time.
            bool first=false; string account; System.Threading.Mutex single=null;
            using(var identity=WindowsIdentity.GetCurrent()) account=identity.User.Value;
            try { single=new System.Threading.Mutex(true,"Global\\AmplifierUnifiedSetup-"+account,out first); }
            catch(Exception) {}
            using(single) {
                if(!first) {
                    Say("Amplifier setup is already running. Use the setup window that is already open.\n\n"+
                        "If you cannot find that window, restart Windows and run setup again.",
                        MessageBoxButtons.OK,MessageBoxIcon.Information);
                    return 2;
                }
                // Check the PC and the installation folder before asking anything:
                // a person must not confirm an installation that cannot start.
                string root,state;
                try { root=Precheck(out state); }
                catch(Exception error) { ShowStop(error); return 1; }
                if(state=="adoption-pending") return AdoptionRecoveryWindow(root);
                if(state=="installed") {
                    try {
                        var maintenance=PackagedMaintenanceOffer(root);
                        if(maintenance!=null) return PackagedMaintenanceWindow(root,maintenance);
                        return OffersPackagedUpgrade(root)?UpgradeWindow(root):OpenInstalled(root);
                    }
                    catch(Exception error) {ShowStop(error);return 1;}
                }
                return InstallWindow(root,state);
            }
        }
        internal static Dictionary<string,object> AdoptExisting(string python, string root,
                Dictionary<string,string> environment) {
            // The canonical child compares and atomically replaces this receipt
            // under its adoption locks. Its parent must not pin the old file
            // against that replacement or the child's exact rollback.
            var replacement=Storage.ReplaceableFile(Path.Combine(root,"consumer-install.json"));
            Exception childFailure=null;
            try {
                var adopted=Json.Deserialize<Dictionary<string,object>>(Child(python,new[]{"-I","-B","-m",
                    "amplifier_web.windows_consumer_adoption","--root",root,"--adopt"},environment));
                Need(adopted!=null && adopted.ContainsKey("committed") && adopted["committed"] is bool &&
                    (bool)adopted["committed"],"The existing installation was not adopted.");
                return adopted;
            } catch(Exception error) { childFailure=error; throw; }
            finally {
                try { replacement.Dispose(); }
                catch(Exception pinFailure) {
                    if(childFailure!=null) throw new AggregateException(
                        "Adoption failed and its private receipt could not be revalidated.",childFailure,pinFailure);
                    throw;
                }
            }
        }
        internal static void PrepareAdoptionRecovery(string root) {
            LogPath=Path.Combine(root,"install.log");
            // This context did not create the original log. Validate and pin the
            // existing private object explicitly before Child appends its result.
            Storage.HoldFile(LogPath,true);
            ChildPrefix="recovery-"+Guid.NewGuid().ToString("N")+"-";
            ChildSequence=0;
        }
        static int AdoptionRecoveryWindow(string root) {
            try {
                string recovered;
                using(Storage=Existing(root)) {
                    PrepareAdoptionRecovery(root);
                    var env=EnvironmentFor(Path.Combine(root,"uv","uv.exe"),Path.Combine(root,"git","cmd","git.exe"));
                    Stage="Checking the earlier setup";
                    var progress=Json.Deserialize<Dictionary<string,object>>(
                        Child(Path.Combine(root,"host","python","python.exe"),new[]{"-B","-I","-m",
                            "amplifier_web.windows_consumer_adoption","--root",root,"--observe"},env));
                    var operation=(Dictionary<string,object>)progress["operation"];
                    Storage.Validate();
                    if(Say(Convert.ToString(progress["message"])+"\n\n"+
                        "Select Yes to recover the earlier installation. It will stay stopped. Select No to leave everything as it is.",
                        MessageBoxButtons.YesNo,MessageBoxIcon.Warning)!=DialogResult.Yes) return 0;
                    Stage="Restoring the earlier installation";
                    // The exact rollback owner must publish private records in
                    // this validated root. Keep its no-DELETE directory pin.
                    Storage.EnableToolWrites(root);
                    var result=Json.Deserialize<Dictionary<string,object>>(
                        Child(Path.Combine(root,"host","python","python.exe"),new[]{"-B","-I","-m",
                            "amplifier_web.windows_consumer_adoption","--root",root,"--rollback",
                            "--operation-id",Convert.ToString(operation["id"])},env));
                    recovered=Convert.ToString(result["message"]);
                    Storage.Validate();
                }
                Say(recovered,MessageBoxButtons.OK,MessageBoxIcon.Information);
                return 0;
            } catch(Exception error) {ShowStop(error);return 1;}
        }
        static int InstallWindow(string root, string state) {
            bool adopting=state=="adopt" || state=="adopt-unfinished";
            if(MessageBox.Show(adopting?
                "Update your existing Amplifier installation and keep its chats, settings and accounts?\n\n"+
                "Finish any running work first. Setup pauses Amplifier through its existing background service, keeps your data in its original folders, "+
                "installs the complete program separately, and leaves it stopped until you choose Start. WSL installations stay in WSL.":
                "Install Amplifier for your Windows account? Setup downloads private prerequisites. "+
                "You do not need WSL, Python, Git or a terminal. This is an unsigned preview; Windows/browser trust "+
                "is separate and no security policy will be bypassed.","Amplifier Setup",
                MessageBoxButtons.OKCancel,MessageBoxIcon.Information)!=DialogResult.OK) return 2;
            using(var form=new Form {Text="Amplifier Setup",ClientSize=new Size(540,140),
                FormBorderStyle=FormBorderStyle.FixedDialog,MaximizeBox=false,MinimizeBox=false}) {
                var label=new Label {Left=20,Top=20,Width=500,Height=55,Text="Preparing the Amplifier folder..."};
                var bar=new ProgressBar {Left=20,Top=85,Width=500,Style=ProgressBarStyle.Marquee};
                form.Controls.Add(label);form.Controls.Add(bar);
                var timer=new System.Windows.Forms.Timer {Interval=250};
                timer.Tick+=(sender,e)=>{label.Text=Stage+"...\n\nKeep this window open. Setup needs no administrator rights.";};
                Task<string> work=null; int result=1;bool settled=false;
                form.FormClosing+=(sender,e)=>{if(!settled)e.Cancel=true;};
                form.Shown+=async(sender,e)=>{
                    timer.Start();work=Task.Run(()=>InstallConsumer(NativePins.ConsumerPlan,root,state));
                    try {
                        await work;result=0;
                        if(adopting) {
                            if(Say("Amplifier is installed, with your chats and settings in their original folders. It remains stopped.\n\n"+
                                "Start Amplifier now? You can also open it later from the Start menu.",
                                MessageBoxButtons.YesNo,MessageBoxIcon.Information)==DialogResult.Yes)
                                Process.Start(AppStart(root));
                        } else Say("Amplifier is installed.\n\nAmplifier now starts in the background and then opens in your browser. "+
                            "The first start can take a few minutes. Follow the messages that appear.\n\n"+
                            "Later, open Amplifier from the Start menu: Amplifier.",
                            MessageBoxButtons.OK,MessageBoxIcon.Information);
                    } catch(Exception error) {
                        ShowStop(error);
                    } finally {settled=true;timer.Stop();form.Close();}
                };
                Application.Run(form);timer.Dispose();return result;
            }
        }
        static void Install(Dictionary<string,string> args, bool background, bool noOpen) {
            string manifest=null, digest=null;
            Need(args.TryGetValue("--prototype-manifest",out manifest) && args.TryGetValue("--manifest-sha256",out digest) &&
                Regex.IsMatch(digest,"^[0-9a-f]{64}$"),"Explicit prototype manifest and SHA-256 required; public Windows activation remains closed.");
            Need(Path.IsPathRooted(manifest) || OfficialAsset(manifest,".json"),"Manifest must be a local reviewed file or exact official HTTPS asset.");
            Platform();
            string python=null, launcher=null, installRoot=null;
            using(Storage=new InstallStorage(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData))) {
                installRoot=Storage.Root;
                LogPath=Path.Combine(Storage.Root,"install.log"); PrivateText(LogPath,"");
                Console.WriteLine("Experimental native setup; NOT qualified public Windows installation.");
                Console.WriteLine("Private location: "+Storage.Root);
                Console.WriteLine("No administrator, PowerShell policy, PATH or trust-store change.");
                Stage="prototype plan";
                var planPath=Path.Combine(Storage.Root,"prototype-plan.json"); CopyOrDownload(manifest,planPath,1048576); CheckHash(planPath,digest);
                var plan=Plan(File.ReadAllText(planPath,Utf8)); var capsuleInfo=Object(plan,"capsule");
                Stage="verified capsule";
                var archive=Path.Combine(Storage.Root,"capsule.zip"); string local;
                CopyOrDownload(args.TryGetValue("--capsule-file",out local)?local:Text(capsuleInfo,"url"),archive,134217728);
                CheckHash(archive,Text(capsuleInfo,"sha256"));
                var capsule=Path.Combine(Storage.Root,"capsule"); Extract(archive,capsule);
                var identity=Json.Deserialize<Dictionary<string,object>>(File.ReadAllText(Path.Combine(capsule,"capsule.json"),Utf8));
                Need(Text(identity,"source")==Text(plan,"source") && Text(identity,"version")==Text(plan,"version") &&
                    Text(identity,"sourceMode")==Text(plan,"sourceMode"),"Capsule identity mismatch.");
                foreach(var relative in new[]{"app","shared","ownership","shared\\projects","workspace","export","cache","python","python-bin","tools","tool-bin","temp"})
                    Storage.EnsureDirectory(Path.Combine(Storage.Root,relative));
                foreach(var relative in new[]{"","cache","python","python-bin","tools","tool-bin","temp"}) Storage.EnableToolWrites(Path.Combine(Storage.Root,relative));
                Stage="verified portable tools";
                var uv=Helper("uv",NativePins.UvUrl,NativePins.UvHash,"uv.exe");
                var git=Helper("git",NativePins.GitUrl,NativePins.GitHash,"cmd\\git.exe");
                foreach(var license in NativePins.UvLicenses) {
                    var notice=Path.Combine(Storage.Root,"uv",license.Key);
                    CopyOrDownload(NativePins.UvLicenseSource+"/"+license.Key,notice,1048576); CheckHash(notice,license.Value);
                }
                Need(File.Exists(Path.Combine(Storage.Root,"git","LICENSE.txt")),"MinGit license missing.");
                var env=EnvironmentFor(uv,git);
                Need(Regex.IsMatch(Child(uv,new[]{"--version"},env),"^uv "+Regex.Escape(NativePins.UvVersion)+@"(?:\s|$)"),"Bootstrap uv mismatch.");
                Stage="private ordinary CPython";
                var patch=Text(plan,"python"); Child(uv,new[]{"python","install",patch,"--no-bin","--no-registry"},env);
                var basePython=Child(uv,new[]{"python","find","--no-project","--managed-python",patch},env);
                Need(basePython.StartsWith(Path.Combine(Storage.Root,"python")+"\\",StringComparison.OrdinalIgnoreCase),"Interpreter escaped private root.");
                Child(basePython,new[]{"-I","-S","-B","-c","import sys,sysconfig,struct; assert sys.platform=='win32' and '.'.join(map(str,sys.version_info[:3]))==sys.argv[1] and sys.version_info[:2]==(3,13) and struct.calcsize('P')==8 and not sysconfig.get_config_var('Py_GIL_DISABLED')",patch},env);
                var checker=Path.Combine(capsule,"source_install.py");
                Stage="source payload validation"; Child(basePython,new[]{"-I","-S","-B",checker,"--validate-source",capsule},env);
                Stage="immutable host installation";
                var venv=Path.Combine(Storage.Root,"host"); Child(uv,new[]{"venv","--python",basePython,venv},env);
                python=Path.Combine(venv,"Scripts","python.exe");
                Child(uv,new[]{"pip","install","--python",python,"--no-index","--no-deps","--link-mode","copy","--require-hashes","--only-binary",":all:","--find-links",Path.Combine(capsule,"wheels"),"-r",Path.Combine(capsule,"requirements.txt")},env);
                Stage="exact Git dependencies";
                Child(uv,new[]{"pip","install","--python",python,"--no-index","--no-deps","--link-mode","copy","--no-require-hashes","--verify-hashes","--only-binary",":all:","--no-binary","amplifier-foundation,amplifier-module-hooks-session-naming,amplifier-memory,amplifier-bundle-context-intelligence","--find-links",Path.Combine(capsule,"build-wheels"),"--build-constraint",Path.Combine(capsule,"build-constraints.txt"),"-r",Path.Combine(capsule,"git-requirements.txt")},env);
                Stage="installed audit"; Child(python,new[]{"-I","-B",checker,"--audit-source",capsule},env); Child(uv,new[]{"pip","check","--python",python},env);
                launcher=Path.Combine(capsule,"launch.py");
                PrivateText(Path.Combine(Storage.Root,"prototype.json"),Json.Serialize(new Dictionary<string,object> {
                    {"schemaVersion",1},{"status","prototype"},{"source",Text(plan,"source")},{"version",Text(plan,"version")},
                    {"manifestSha256",digest},{"capsuleSha256",Text(capsuleInfo,"sha256")},{"python",python},{"uv",uv},{"git",git},
                    {"sourceMode","pinned-vcs"},{"bootstrapUv",NativePins.UvVersion},{"bootstrapEntry","native-dotnet-framework"},
                    {"delivery",args.ContainsKey("--capsule-file")?"staged-local-capsule":"official-https-capsule"}
                }));
                // The existing launcher validates this receipt. Publish it only
                // after package audits, but before asking that owner to read it.
                Stage="launcher identity";
                Child(python,new[]{"-I","-B",launcher,"--check"},env);
                var shortcut=Shortcut(python,launcher,background); Storage.Validate();
                Console.WriteLine("Setup prepared. Launch or relaunch: "+shortcut);
                Console.WriteLine("Background selection: "+background+". Start at sign-in; stop at sign-out. Not an SCM service.");
                Console.WriteLine("Prior installs remain untouched. Browser trust is an explicit first-launch decision.");
            }
            if(!noOpen) {
                Stage="selected launcher";
                var entry=background?Path.Combine(Path.GetDirectoryName(python),"pythonw.exe"):python;
                Need(File.Exists(entry),"Installed windowless launcher missing.");
                Process.Start(new ProcessStartInfo(entry,"-I -B "+Quote(launcher)+(background?" --background":"")) {UseShellExecute=true,WorkingDirectory=installRoot});
            }
        }
        [STAThread]
        internal static int Main(string[] values) {
            try {
                if(values.Length==0 && NativePins.ConsumerPlan!="") return ConsumerWindow();
                if(values.Length==1 && values[0]=="--self-test") {
                    Need(Quote("a b")=="\"a b\"" && Quote("a\\")=="\"a\\\\\"","Native quoting regression.");
                    Need(!OfficialAsset("https://github.com/microsoft/amplifier-unified/releases/download/main/a.zip",".zip"),"Moving asset accepted.");
                    Console.WriteLine("Native entry self-test passed; no install, policy or network effects."); return 0;
                }
                var args=new Dictionary<string,string>(); bool background=false,noOpen=false;
                for(int i=0;i<values.Length;i++) {
                    if(values[i]=="--background") {Need(!background,"Duplicate switch."); background=true;}
                    else if(values[i]=="--no-open") {Need(!noOpen,"Duplicate switch."); noOpen=true;}
                    else {Need(new[]{"--prototype-manifest","--manifest-sha256","--capsule-file"}.Contains(values[i]) && i+1<values.Length && !args.ContainsKey(values[i]),"Invalid/duplicate native entry argument.");args.Add(values[i],values[++i]);}
                }
                ServicePointManager.SecurityProtocol|=SecurityProtocolType.Tls12;
                Install(args,background,noOpen); return 0;
            } catch(Exception) {
                // No exception text, raw child output, paths from remote errors or
                // environment values. Retain exact private stage, not a false retry.
                Console.Error.WriteLine("Native prototype stopped at "+Stage+"; no automatic retry. Keep the printed private directory for review.");
                return 1;
            }
        }
    }
}
