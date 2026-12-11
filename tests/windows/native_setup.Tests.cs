// Compile beside the actual consumer setup sources with this explicit entry.
// Native checks of the installation folder, its ownership checks, removal and
// plain stop messages. Synthetic cases use owned temporary folders; an optional
// original archive uses a short owned LocalAppData folder. All are removed.
// No download, task
// change, registry, trust or policy effect. The one window is the second
// setup run's progress window, with this program in place of the
// installation's Python; it closes by itself and no message is shown.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net;
using System.Reflection;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Threading;
using System.Web.Script.Serialization;

namespace UnifiedBootstrap {
    internal static class NativeSetupTests {
        static int assertions;
        static void Need(bool actual, string what) {
            assertions++;
            if(!actual) throw new Exception("Native setup assertion failed: "+what);
        }
        static bool Refused(Action action) {
            try { action(); return false; } catch(Exception) { return true; }
        }
        static string Long(string path) { return "\\\\?\\"+path; }
        // A folder as setup creates it: this person is the owner, no other access.
        static string Make(string parent, string name) {
            using(var storage=new InstallStorage(parent,name)) return storage.Root;
        }
        static void PrivateText(InstallStorage storage, string name, string value) {
            byte[] bytes=System.Text.Encoding.UTF8.GetBytes(value);
            using(var stream=storage.CreateFile(Path.Combine(storage.Root,name))) {
                stream.Write(bytes,0,bytes.Length); stream.Flush(true);
            }
        }
        static void PrivateText(string root, string name, string value) {
            using(var storage=new InstallStorage(Path.GetDirectoryName(root),Path.GetFileName(root),true))
                PrivateText(storage,name,value);
        }
        static void Archive(string path, int count, Func<int,string> name, int bytes) {
            using(var zip=ZipFile.Open(path,ZipArchiveMode.Create))
                for(int index=0;index<count;index++)
                    using(var stream=zip.CreateEntry(name(index),CompressionLevel.NoCompression).Open())
                        for(int item=0;item<bytes;item++) stream.WriteByte((byte)(index%251));
        }
        static void Extract(InstallStorage storage, string archive, string destination,
                            int entries=4096, long bytes=536870912, bool complete=false) {
            // Invoke the actual private extractor; no test copy of its algorithm.
            var field=typeof(NativeInstaller).GetField("Storage",BindingFlags.Static|BindingFlags.NonPublic);
            var method=typeof(NativeInstaller).GetMethod("Extract",BindingFlags.Static|BindingFlags.NonPublic);
            object previous=field.GetValue(null);
            try {
                field.SetValue(null,storage);
                try { method.Invoke(null,new object[]{archive,destination,entries,bytes,complete}); }
                catch(TargetInvocationException error) { throw error.InnerException; }
            } finally { field.SetValue(null,previous); }
        }
        static void ArchiveRefusal(string work, string name, string archive, string reason,
                                   int entries, long bytes, bool complete) {
            string root;
            using(var storage=new InstallStorage(work,name)) {
                root=storage.Root;
                PrivateText(storage,NativeInstaller.Started,"{}");
                string destination=Path.Combine(root,"host");
                Exception refusal=null;
                try { Extract(storage,archive,destination,entries,bytes,complete); }
                catch(Exception error) { refusal=error; }
                Need(refusal!=null && (string)NativeInstaller.FailureSummary(refusal,"Unpacking Amplifier")["reason"]==reason,
                    name+": the expected archive boundary refused it");
                Need(!Directory.Exists(destination) && Directory.GetFileSystemEntries(root).Length==1,
                    name+": refusal precedes every destination write");
                storage.Validate();
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),name+": original unfinished cleanup completed");
        }
        static void CheckExtracted(InstallStorage storage, string archive, string destination) {
            var field=typeof(NativeInstaller).GetField("Storage",BindingFlags.Static|BindingFlags.NonPublic);
            var method=typeof(NativeInstaller).GetMethod("CheckExtracted",BindingFlags.Static|BindingFlags.NonPublic);
            object previous=field.GetValue(null);
            try {
                field.SetValue(null,storage);
                try {method.Invoke(null,new object[]{archive,destination,200001,8589934592L});}
                catch(TargetInvocationException error) {throw error.InnerException;}
            } finally {field.SetValue(null,previous);}
        }
        static Dictionary<string,object> ArchiveChecks(string work, string original) {
            var report=new Dictionary<string,object>();
            string archive=Path.Combine(work,"many-files.zip");
            Archive(archive,4200,index=>"packages/p"+(index%8)+"/f"+index.ToString("D5"),1);
            string root, destination, first;
            using(var storage=new InstallStorage(work,"LargeArchive")) {
                root=storage.Root; destination=Path.Combine(root,"host");
                PrivateText(storage,NativeInstaller.Started,"{}");
                storage.HoldFile(Path.Combine(root,NativeInstaller.Started),false);
                Extract(storage,archive,destination,200001,8589934592L,true);
                Need(Directory.GetFiles(destination,"*",SearchOption.AllDirectories).Length==4200,
                    "all 4200 files extracted through the real native owner");
                Need(Directory.GetDirectories(destination,"*",SearchOption.AllDirectories).Length==9,
                    "implicit archive parent directories were created");
                for(int index=0;index<4200;index++) {
                    byte[] value=File.ReadAllBytes(Path.Combine(destination,"packages","p"+(index%8),"f"+index.ToString("D5")));
                    Need(value.Length==1 && value[0]==(byte)(index%251),"extracted file content "+index);
                }
                first=Path.Combine(destination,"packages","p0","f00000");
                Need(Refused(()=>File.Move(first,first+"-moved")),"extracted file stays pinned against replacement");
                Need(Refused(()=>{ using(var stream=new FileStream(first,FileMode.Open,FileAccess.Write,FileShare.ReadWrite|FileShare.Delete)) {} }),
                    "extracted file still refuses another writer");
                Need(Refused(()=>Directory.Move(destination,destination+"-moved")),"archive directory stays pinned");
                Need(Refused(()=>Directory.Move(root,root+"-moved")),"installation root stays pinned");
                Need(Refused(()=>File.Delete(Path.Combine(root,NativeInstaller.Started))),"reservation retains preexisting pins");
                Need(Refused(()=>storage.ReserveArchive(1,1)),"complete archive reservation is one-shot");
                storage.Validate();
            }
            File.Move(first,first+"-moved"); File.Move(first+"-moved",first);
            Need(File.Exists(first),"file replacement becomes possible only after the owning pins close");
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"large extracted unfinished tree removed by the original owner");
            report["filesExtracted"]=4200; report["implicitDirectories"]=9;
            report["sharingPreserved"]=true; report["unfinishedRemoved"]=true;

            ArchiveRefusal(work,"DefaultBound",archive,"archive-entry-limit",4096,536870912,false);
            string ordinaryArchive=Path.Combine(work,"ordinary-helper.zip");
            // Fewer than 4096 ZIP entries, but more than 4096 total native pins.
            // The complete-host allowance must not leak into ordinary helpers.
            Archive(ordinaryArchive,1400,index=>"p"+index.ToString("D4")+"/d/f",0);
            using(var storage=new InstallStorage(work,"OrdinaryBudget")) {
                root=storage.Root; PrivateText(storage,NativeInstaller.Started,"{}");
                Exception refusal=null;
                try { Extract(storage,ordinaryArchive,Path.Combine(root,"helper")); }
                catch(Exception error) { refusal=error; }
                Need(refusal!=null && (string)NativeInstaller.FailureSummary(refusal,"Unpacking helper")["reason"]=="pin-capacity",
                    "ordinary helpers retain their 4096 native-pin bound");
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"partial ordinary-helper extraction is cleaned by the original owner");
            report["ordinaryPinBudgetPreserved"]=true;
            string longArchive=Path.Combine(work,"long-path.zip");
            string longName=new string('p',241-Path.Combine(work,"PathBound","host").Length-1);
            Archive(longArchive,1,index=>longName,1);
            ArchiveRefusal(work,"PathBound",longArchive,"archive-path-length",4096,536870912,true);
            string bytesArchive=Path.Combine(work,"expanded.zip");
            Archive(bytesArchive,1,index=>"implicit/large",17);
            ArchiveRefusal(work,"ExpandedBound",bytesArchive,"archive-expanded-limit",4096,16,true);
            string filesArchive=Path.Combine(work,"file-limit.zip");
            Archive(filesArchive,200002,index=>"f"+index.ToString("D6"),0);
            ArchiveRefusal(work,"FileBound",filesArchive,"archive-file-limit",200002,8589934592L,true);
            File.Delete(filesArchive);
            string dirsArchive=Path.Combine(work,"directory-limit.zip");
            // 4001 disjoint chains of 50 implicit directories exceed 200001
            // directory pins with only 4001 ZIP entries and short native paths.
            string chain=String.Concat(Enumerable.Repeat("d/",49));
            Archive(dirsArchive,4001,index=>"p"+index.ToString("D4")+"/"+chain+"f",0);
            ArchiveRefusal(work,"DirectoryBound",dirsArchive,"archive-directory-limit",4096,8589934592L,true);
            File.Delete(dirsArchive);
            using(var storage=new InstallStorage(work,"Reservation")) {
                root=storage.Root; PrivateText(storage,NativeInstaller.Started,"{}");
                foreach(var counts in new[]{new[]{0,1},new[]{1,0},new[]{200002,1},new[]{1,200002}})
                    Need(Refused(()=>storage.ReserveArchive(counts[0],counts[1])),"out-of-budget reservation refused");
                Need(Directory.GetFileSystemEntries(root).Length==1,"invalid reservation writes no destination");
                storage.ReserveArchive(1,1);
                Need(Refused(()=>storage.ReserveArchive(1,1)),"a second reservation cannot expand the allowance");
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"reservation fixture removed");
            report["prewriteRefusals"]=new[]{"default-entry","expanded-bytes","files","implicit-directories","reservation"};
            if(original!=null) report["original"]=OriginalArchiveCheck(original);
            return report;
        }
        static void MaintenanceChecks(string work) {
            var json=new JavaScriptSerializer();
            var delivery=new Dictionary<string,object>{{"url","https://github.com/microsoft/amplifier-unified/releases/download/v1.2.4/amplifier-unified-1.2.4-windows-x86_64.zip"},
                {"sha256",new string('a',64)},{"manifestSha256",new string('b',64)},{"target","windows-x86_64"}};
            var selected=new Dictionary<string,object>{{"version","1.2.4"},{"source",new string('c',40)},{"delivery",delivery}};
            var installed=new Dictionary<string,object>{{"schema",2},{"kind","windows-consumer-packaged"},
                {"version","1.2.3"},{"revision",new string('d',40)},{"delivery",delivery}};
            Need(NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected),"older packaged bootstrap offers explicit maintenance");
            installed["version"]="1.2.4";installed["revision"]=selected["source"];
            Need(NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected),"same exact package offers explicit repair");
            var retry=new NativeInstaller.PackagedMaintenance("owned-stage",false,"terminal-digest","selection-digest",true);
            Need(retry.Retry && !retry.Recovery && !retry.CleanupOnly,"explicit new repair is separate from uncertain recovery and cleanup");
            installed["revision"]=new string('e',40);
            Need(Refused(()=>NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected)),"same version cannot change source identity");
            installed["revision"]=selected["source"];
            var altered=json.Deserialize<Dictionary<string,object>>(json.Serialize(delivery));
            altered["sha256"]=new string('f',64);installed["delivery"]=altered;
            Need(Refused(()=>NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected)),"same version cannot change sealed archive");
            installed["version"]="1.2.5";
            Need(!NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected),"older setup does not downgrade a newer bootstrap");
            installed["version"]="unreadable";
            Need(Refused(()=>NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected)),"unreadable installed version refuses");
            installed["version"]="1.2.3";installed["kind"]="windows-consumer-preview";
            Need(Refused(()=>NativeInstaller.PackagedSelectionNeedsUpdate(installed,selected)),"legacy route is not packaged maintenance");
            string root=Path.Combine(Path.GetTempPath(),"Amplifier");
            string payload=Path.Combine(root,"new");
            Need(NativeInstaller.MaintenancePayload(root,payload)==payload,"exact short private stage accepted");
            foreach(string bad in new[]{Path.Combine(root,"host"),Path.Combine(root,"temp","u1234abcd"),
                Path.Combine(root,"NEW"),Path.Combine(root,"new","host"),
                Path.Combine(root,"temp","..","new"),Path.Combine(root+"-other","new")})
                Need(Refused(()=>NativeInstaller.MaintenancePayload(root,bad)),"foreign, aliased or malformed maintenance stage refused");
            byte[] selection=System.Text.Encoding.UTF8.GetBytes("exact immutable selection");
            using(var storage=new InstallStorage(work,"MaintenanceSelection")) {
                root=storage.Root;PrivateText(storage,NativeInstaller.Started,"{}");
                NativeInstaller.ClaimMaintenanceSelection(storage,root,selection);
                NativeInstaller.ClaimMaintenanceSelection(storage,root,selection);
                Need(Refused(()=>NativeInstaller.ClaimMaintenanceSelection(storage,root,new byte[]{1,2,3})),
                    "another selection cannot overwrite the claimed fixed slot");
                Need(File.ReadAllBytes(Path.Combine(root,"new.json")).SequenceEqual(selection),
                    "the original selected bytes remain intact");
                storage.Validate();
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"selection fixture cleanup");
            using(var storage=new InstallStorage(work,"MaintenanceOrphan")) {
                root=storage.Root;PrivateText(storage,NativeInstaller.Started,"{}");
                PrivateText(storage,"new.zip","unbound archive");
                Need(Refused(()=>NativeInstaller.ClaimMaintenanceSelection(storage,root,selection)),
                    "unbound retained archive cannot be adopted");
                Need(!File.Exists(Path.Combine(root,"new.json")),"refusal leaves the fixed slot unclaimed");
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"unbound archive fixture cleanup");
            string pathArchive=Path.Combine(work,"maintenance-path-budget.zip");
            using(var storage=new InstallStorage(work,"MaintenancePaths")) {
                root=storage.Root;PrivateText(storage,NativeInstaller.Started,"{}");
                string relative=new string('p',240-Path.Combine(root,"host").Length-1);
                Need(Path.Combine(root,"host",relative).Length==240 && Path.Combine(root,"new",relative).Length==239 &&
                    Path.Combine(root,"temp","u1234abcd",relative).Length>240,
                    "every installable host path fits the fixed maintenance stage");
                Archive(pathArchive,1,index=>relative,1);
                Extract(storage,pathArchive,Path.Combine(root,"new"),200001,8589934592L,true);
                Need(File.Exists(Path.Combine(root,"new",relative)),"near-bound maintenance extraction succeeds");
                storage.Validate();
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"near-bound stage fixture cleanup");
            using(var storage=new InstallStorage(work,"MaintenanceRecord")) {
                root=storage.Root;PrivateText(storage,NativeInstaller.Started,"{}");
                storage.EnsureDirectory(Path.Combine(root,"config","services"));
                PrivateText(storage,Path.Combine("config","services","journal.json"),"{\"done\":true}");
            }
            using(var storage=new InstallStorage(work,"MaintenanceRecord",true)) {
                var record=NativeInstaller.PrivateObject(storage,Path.Combine(root,"config","services","journal.json"));
                Need(record["done"] is bool && (bool)record["done"],"nested private journal traversed and pinned before reading");
                storage.Validate();
            }
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"nested journal fixture cleanup");
            string retainedArchive=Path.Combine(work,"maintenance-retained.zip"), retainedFile;
            Archive(retainedArchive,3,index=>"python/file"+index,1);
            using(var storage=new InstallStorage(work,"MaintenanceRetained")) {
                root=storage.Root;PrivateText(storage,NativeInstaller.Started,"{}");
                Extract(storage,retainedArchive,Path.Combine(root,"new"),200001,8589934592L,true);
                retainedFile=Path.Combine(root,"new","python","file0");
            }
            using(var storage=new InstallStorage(work,"MaintenanceRetained",true)) {
                CheckExtracted(storage,retainedArchive,Path.Combine(root,"new"));
                Need(!Directory.Exists(Path.Combine(root,"host")),"retained verification needs no installed host");
                Need(Refused(()=>File.WriteAllText(retainedFile,"changed")),"retained source remains pinned after verification");
            }
            byte[] original=File.ReadAllBytes(retainedFile);
            File.WriteAllText(retainedFile,"changed");
            using(var storage=new InstallStorage(work,"MaintenanceRetained",true))
                Need(Refused(()=>CheckExtracted(storage,retainedArchive,Path.Combine(root,"new"))),"changed retained source refuses before execution");
            File.WriteAllBytes(retainedFile,original);
            string extra=Path.Combine(root,"new","unexpected.py");File.WriteAllText(extra,"extra source");
            using(var storage=new InstallStorage(work,"MaintenanceRetained",true))
                Need(Refused(()=>CheckExtracted(storage,retainedArchive,Path.Combine(root,"new"))),"unlisted retained source refuses before execution");
            File.Delete(extra);
            NativeInstaller.RemoveUnfinished(root);
            Need(!Directory.Exists(root),"retained source fixture cleanup");
        }
        static Dictionary<string,object> OriginalArchiveCheck(string archive) {
            int entries, files; long expanded;
            using(var zip=ZipFile.OpenRead(archive)) {
                entries=zip.Entries.Count; files=zip.Entries.Count(entry=>!entry.FullName.EndsWith("/",StringComparison.Ordinal));
                expanded=zip.Entries.Sum(entry=>entry.Length);
            }
            Need(files>4096,"selected original is a complete host above the old pin budget");
            // Preserve the product's 240-character path bound. An original host
            // has longer paths than the small fixtures, so use a short owned root
            // directly under LocalAppData, never an existing installation.
            string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string name="AX6-"+Guid.NewGuid().ToString("N").Substring(0,6);
            string root=null;
            var clock=Stopwatch.StartNew();
            try {
                using(var storage=new InstallStorage(local,name)) {
                    root=storage.Root; PrivateText(storage,NativeInstaller.Started,"{}");
                    string destination=Path.Combine(root,"host");
                    Extract(storage,archive,destination,200001,8589934592L,true);
                    Need(Directory.GetFiles(destination,"*",SearchOption.AllDirectories).Length==files,"original host file count preserved");
                    string first=Directory.EnumerateFiles(destination,"*",SearchOption.AllDirectories).First();
                    Need(Refused(()=>File.Move(first,first+"-moved")),"original host files remain pinned");
                    storage.Validate();
                }
                NativeInstaller.RemoveUnfinished(root);
                Need(!Directory.Exists(root),"original payload extraction cleaned without running its programs");
                return new Dictionary<string,object>{{"entries",entries},{"files",files},{"expandedBytes",expanded},
                    {"elapsedMilliseconds",clock.ElapsedMilliseconds},{"executed",false},{"cleanup",true}};
            } finally {
                // Only this invocation's exclusively created fixture root. A
                // failed assertion must not leave a second extracted host behind.
                if(root!=null && Directory.Exists(root)) Clean(Long(root));
            }
        }
        static void FailureChecks(string work) {
            var json=new JavaScriptSerializer();
            var error=new IOException("Bootstrap pin budget exceeded.");
            var summary=NativeInstaller.FailureSummary(error,"Unpacking Amplifier");
            Need(String.Join(",",summary.Keys.OrderBy(key=>key,StringComparer.Ordinal))=="hresult,reason,schema,stage,type",
                "failure summary has only the finite public diagnostic fields");
            Need((int)summary["schema"]==1 && (string)summary["stage"]=="Unpacking Amplifier" &&
                (string)summary["reason"]=="pin-capacity" && (string)summary["type"]=="System.IO.IOException" &&
                (int)summary["hresult"]==error.HResult,"known native failure retains stage/type/number/reason");
            string secret="private-api-key-and-user-path";
            string encoded=json.Serialize(NativeInstaller.FailureSummary(new IOException(secret,new Exception(secret)),"file://"+secret));
            Need(!encoded.Contains(secret) && encoded.Contains("unclassified") && encoded.Contains("unknown"),
                "raw messages, inner failures and noncanonical stages never enter the summary");
            string root;
            using(var storage=new InstallStorage(work,"FailureRecord")) {
                root=storage.Root; PrivateText(storage,NativeInstaller.Started,"{}");
            }
            // The install context is disposed, as in the real catch after unpack.
            Need(NativeInstaller.RecordFailure(root,error),"failure is recorded after the install context closes");
            Need(NativeInstaller.RecordFailure(root,new IOException(secret)),"a second bounded failure appends privately");
            string log=Path.Combine(root,"install.log"), contents=File.ReadAllText(log);
            Need(contents.Split(new[]{'\n'},StringSplitOptions.RemoveEmptyEntries).Length==2 &&
                contents.Contains("pin-capacity") && !contents.Contains(secret),"private log retains finite original failure");
            var owner=new FileInfo(log).GetAccessControl().GetOwner(typeof(SecurityIdentifier));
            using(var identity=WindowsIdentity.GetCurrent()) Need(owner.Equals(identity.User),"diagnostic file belongs to the account");
            using(var held=new FileStream(log,FileMode.Open,FileAccess.ReadWrite,FileShare.None))
                Need(Refused(()=>NativeInstaller.RemoveUnfinished(root)),"cleanup refuses to discard diagnostics that cannot be copied");
            Need(Directory.Exists(root) && File.ReadAllText(log)==contents,"failed diagnostic copy leaves original root and log intact");
            NativeInstaller.Diagnostics=null;
            NativeInstaller.RemoveUnfinished(root);
            string saved=NativeInstaller.Diagnostics;
            Need(!Directory.Exists(root) && saved!=null && Path.GetDirectoryName(saved)==work &&
                File.ReadAllText(Path.Combine(saved,"install.log"))==contents,"original cleanup retains exact diagnostics beside the installation");
            Clean(saved);
        }
        const string ReceiptOriginal="{\"state\":\"original\"}\n";
        const string ReceiptAdopted="{\"state\":\"adopted\"}\n";
        static void DirectoryInputs(InstallStorage storage) {
            string root=storage.Root;
            storage.TrustExecutable(Path.Combine(root,"new","python","python.exe"));
            foreach(string name in new[]{"directory-fixture.json","new.json","new.zip"})
                storage.HoldFile(Path.Combine(root,name),false);
        }
        static Dictionary<string,object> DirectoryCall(string python, string fixture, string root, string action,
                                                       int expected=0) {
            var args=new[]{"-I","-S","-B",fixture,"--directory-child",root,action};
            var info=new ProcessStartInfo(python,String.Join(" ",args.Select(NativeInstaller.Quote))) {
                UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardError=true,
                WorkingDirectory=root
            };
            using(var process=new Process {StartInfo=info}) {
                process.Start();
                var stdout=process.StandardOutput.ReadToEndAsync();
                var stderr=process.StandardError.ReadToEndAsync();
                if(!process.WaitForExit(30000)) {
                    process.Kill(); process.WaitForExit();
                    throw new Exception("Owned directory fixture child timed out.");
                }
                string output=stdout.Result, error=stderr.Result;
                Need(output.Length<=4096 && error.Length<=8192,"directory child output is bounded");
                Need(process.ExitCode==expected,"directory child preserves its expected exit status");
                if(expected!=0) Need(error.Contains("synthetic maintenance child failure after rollback"),
                    "the failed directory child retains its cause");
                return new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(output);
            }
        }
        static int DirectoryRefusal(Dictionary<string,object> result) {
            var rename=(Dictionary<string,object>)result["rename"];
            Need(!(bool)rename["ok"] && (string)rename["errorType"]=="PermissionError",
                "the old strict LIST root pin refuses the real os.rename");
            int error=Convert.ToInt32(rename["winError"]);
            Need(error==5 || error==32,"the native directory refusal is access/sharing, not another failure");
            Need((bool)result["restored"] && !(bool)result["newHostInstalled"] &&
                !((System.Collections.IEnumerable)result["receiptReplacements"]).Cast<object>().Any(),
                "strict refusal leaves original host and receipt bytes with no backup");
            return error;
        }
        static void DirectoryRoundtrip(Dictionary<string,object> result) {
            Need((bool)((Dictionary<string,object>)result["rename"])["ok"] &&
                (bool)result["newHostInstalled"] && (bool)result["restored"],
                "write-sharing permits old-host preservation, new sibling and exact rollback");
            var replacements=((System.Collections.IEnumerable)result["receiptReplacements"]).Cast<Dictionary<string,object>>().ToArray();
            Need(replacements.Length==2 && replacements.All(row=>(bool)row["ok"]),
                "the canonical private writer publishes and restores the unpinned synthetic receipt");
        }
        static void DirectoryPinsRemain(string root, string work) {
            Need(Refused(()=>Directory.Move(root,root+"-moved")),"write-sharing keeps root no-DELETE custody");
            Need(Refused(()=>Directory.Move(work,work+"-moved")),"write-sharing leaves ancestor pins strict");
            string payload=Path.Combine(root,"new");
            Need(Refused(()=>Directory.Move(payload,payload+"-moved")),"the immutable new payload stays pinned");
            foreach(string relative in new[]{"directory-fixture.json","new.json","new.zip",Path.Combine("new","python","python.exe")})
                Need(Refused(()=>File.Delete(Path.Combine(root,relative))),"immutable file pin remains: "+relative);
            Need(File.ReadAllText(Path.Combine(root,"new","python","python.exe"))=="synthetic staged program\n" &&
                File.ReadAllText(Path.Combine(root,"new.json"))=="synthetic selection\n" &&
                File.ReadAllText(Path.Combine(root,"new.zip"))=="synthetic archive\n",
                "staged program, selection and archive bytes stay unchanged");
        }
        static Dictionary<string,object> DirectoryCustodyChecks(string work, string python, string fixture) {
            string root;
            // Close creation handles before reopening setup's existing-root
            // context. The incumbent host must not itself be pinned by this test.
            using(var created=new InstallStorage(work,"MaintenanceDirectory")) {
                root=created.Root;
                PrivateText(created,"directory-fixture.json","{\"schema\":1,\"purpose\":\"native-setup-directory-custody\"}");
                PrivateText(created,"consumer-install.json",ReceiptOriginal);
                created.CreateDirectory(Path.Combine(root,"host"));
                PrivateText(created,Path.Combine("host","old.txt"),"synthetic previous host\n");
                created.EnsureDirectory(Path.Combine(root,"new","python"));
                PrivateText(created,Path.Combine("new","python","python.exe"),"synthetic staged program\n");
                PrivateText(created,"new.json","synthetic selection\n");
                PrivateText(created,"new.zip","synthetic archive\n");
            }
            var nativeErrors=new List<int>();
            using(var storage=new InstallStorage(work,"MaintenanceDirectory",true)) {
                DirectoryInputs(storage);storage.Validate();
                nativeErrors.Add(DirectoryRefusal(DirectoryCall(python,fixture,root,"roundtrip")));
                Need(Refused(()=>storage.EnableToolWrites(Path.Combine(work,"foreign"))),"foreign directory cannot receive write sharing");
                Need(Refused(()=>storage.EnableToolWrites(Path.Combine(root,"new.json"))),"immutable file cannot receive directory write sharing");
                storage.EnableToolWrites(root);
                DirectoryRoundtrip(DirectoryCall(python,fixture,root,"roundtrip"));
                DirectoryPinsRemain(root,work);storage.Validate();
            }
            bool childFailure=false;
            try {
                using(var storage=new InstallStorage(work,"MaintenanceDirectory",true)) {
                    DirectoryInputs(storage);storage.Validate();
                    nativeErrors.Add(DirectoryRefusal(DirectoryCall(python,fixture,root,"roundtrip")));
                    storage.EnableToolWrites(root);
                    DirectoryRoundtrip(DirectoryCall(python,fixture,root,"fail",23));
                    childFailure=true;
                    DirectoryPinsRemain(root,work);storage.Validate();
                    throw new InvalidOperationException("synthetic parent sees failed maintenance child");
                }
            } catch(InvalidOperationException error) {
                Need(error.Message=="synthetic parent sees failed maintenance child" && childFailure,
                    "a failed child unwinds the same existing storage context");
            }
            using(var storage=new InstallStorage(work,"MaintenanceDirectory",true)) {
                DirectoryInputs(storage);storage.Validate();
                nativeErrors.Add(DirectoryRefusal(DirectoryCall(python,fixture,root,"roundtrip")));
            }
            // Once that context ends every retained pin is gone. Reopening it
            // above, rather than a global default change, restored strict sharing.
            Directory.Move(root,root+"-moved");Directory.Move(root+"-moved",root);
            string staged=Path.Combine(root,"new");
            Directory.Move(staged,staged+"-moved");Directory.Move(staged+"-moved",staged);
            using(var released=new FileStream(Path.Combine(staged,"python","python.exe"),FileMode.Open,
                    FileAccess.ReadWrite,FileShare.None)) Need(released.Length>0,"disposed immutable file pin is released");
            Need(File.ReadAllText(Path.Combine(root,"host","old.txt"))=="synthetic previous host\n" &&
                File.ReadAllText(Path.Combine(root,"consumer-install.json"))==ReceiptOriginal &&
                !Directory.Exists(Path.Combine(root,"launcher-synthetic")),"every synthetic child finishes with original bytes");
            return new Dictionary<string,object>{{"scratchRoot",root},{"originalSharingFailure",true},{"nativeErrors",nativeErrors},
                {"replacementAndRollback",true},{"otherPinsPreserved",true},{"childFailureRetained",childFailure},
                {"failureExitCode",23},{"strictAfterReopen",true},{"releasedAfterDispose",true}};
        }
        static void ReceiptFiles(InstallStorage storage) {
            PrivateText(storage,"receipt-fixture.json","{\"schema\":1,\"purpose\":\"native-setup-receipt-handoff\"}");
            storage.HoldFile(Path.Combine(storage.Root,"receipt-fixture.json"),false);
            PrivateText(storage,"consumer-install.json",ReceiptOriginal);
        }
        static int ReceiptProcess(string python, string fixture, string root, string action,
                                  out string output, out string error) {
            // Run the canonical writer. File.Replace opens the parent for write
            // and would test a different boundary from the actual adoption child.
            var args=new[]{"-I","-B",fixture,"--receipt-child",root,action};
            var info=new ProcessStartInfo(python,String.Join(" ",args.Select(NativeInstaller.Quote))) {
                UseShellExecute=false,CreateNoWindow=true,RedirectStandardOutput=true,RedirectStandardError=true,
                WorkingDirectory=root
            };
            using(var process=new Process {StartInfo=info}) {
                process.Start();
                var stdout=process.StandardOutput.ReadToEndAsync();
                var stderr=process.StandardError.ReadToEndAsync();
                if(!process.WaitForExit(30000)) {
                    process.Kill(); process.WaitForExit();
                    throw new Exception("Owned receipt fixture child timed out.");
                }
                output=stdout.Result; error=stderr.Result;
                Need(output.Length<=4096 && error.Length<=8192,"receipt child output is bounded");
                return process.ExitCode;
            }
        }
        static Dictionary<string,object> ReceiptCall(string python, string fixture, string root, string action,
                                                     int expected=0) {
            string output,error;
            int code=ReceiptProcess(python,fixture,root,action,out output,out error);
            Need(code==expected,"canonical receipt child exits with its expected status");
            return new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(output);
        }
        static void ReceiptAttempts(Dictionary<string,object> result, bool success, string contents) {
            var attempts=(System.Collections.IEnumerable)result["attempts"];
            int count=0;
            foreach(Dictionary<string,object> attempt in attempts) {
                count++;
                Need((bool)attempt["ok"]==success,"canonical adoption and rollback replacement status");
                if(!success) Need(Convert.ToInt32(attempt["winError"])==32,"original receipt pin causes WinError 32");
            }
            Need(count==2 && (string)result["receipt"]==contents,"both canonical replacement attempts preserve expected receipt");
        }
        static object InvokeInstaller(string name, params object[] arguments) {
            var method=typeof(NativeInstaller).GetMethod(name,BindingFlags.Static|BindingFlags.NonPublic);
            Need(method!=null,"actual native installer lifecycle method exists: "+name);
            try { return method.Invoke(null,arguments); }
            catch(TargetInvocationException error) { throw error.InnerException; }
        }
        static void InstallerContext(InstallStorage storage, string prefix, Action action) {
            var names=new[]{"Storage","LogPath","ChildPrefix","ChildSequence","Stage"};
            var fields=names.Select(name=>typeof(NativeInstaller).GetField(name,
                BindingFlags.Static|BindingFlags.NonPublic|BindingFlags.Public)).ToArray();
            var previous=fields.Select(field=>field.GetValue(null)).ToArray();
            try {
                fields[0].SetValue(null,storage); fields[1].SetValue(null,Path.Combine(storage.Root,"install.log"));
                fields[2].SetValue(null,prefix); fields[3].SetValue(null,0);
                fields[4].SetValue(null,"Pausing Amplifier and keeping your chats and settings");
                action();
            } finally { for(int index=0;index<fields.Length;index++) fields[index].SetValue(null,previous[index]); }
        }
        static int ReceiptStandIn(string[] args) {
            // The real adoption/recovery Child starts this narrow stand-in.
            // Its receipt effect goes through canonical Python; no installed
            // service or adoption lifecycle runs in this synthetic fixture.
            string root=Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_RECEIPT_ROOT");
            string action=Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_RECEIPT_ACTION");
            var expected=new[]{"-I","-B","-m","amplifier_web.windows_consumer_adoption","--root",root,"--adopt"};
            bool adopt=new[]{"adopt","fail","remove-fail"}.Contains(action) && args.SequenceEqual(expected);
            bool observe=action=="observe" && args.SequenceEqual(new[]{"-B","-I","-m",
                "amplifier_web.windows_consumer_adoption","--root",root,"--observe"});
            bool rollback=new[]{"roundtrip","fail"}.Contains(action) && args.SequenceEqual(new[]{"-B","-I","-m",
                "amplifier_web.windows_consumer_adoption","--root",root,"--rollback","--operation-id","synthetic-receipt-recovery"});
            if(root==null || !(adopt || observe || rollback)) return 9;
            string output,error;
            int code=ReceiptProcess(Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_RECEIPT_PYTHON"),
                Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_RECEIPT_FIXTURE"),root,action,out output,out error);
            Console.Out.Write(output); Console.Error.Write(error); return code;
        }
        static void AdoptionChildCheck(string work, string python, string fixture, string action, string name) {
            using(var storage=new InstallStorage(work,name)) {
                string root=storage.Root, receipt=Path.Combine(root,"consumer-install.json");
                ReceiptFiles(storage); storage.HoldFile(receipt,false); storage.EnableToolWrites(root);
                PrivateText(storage,"install.log","original log\r\n"); storage.HoldFile(Path.Combine(root,"install.log"),true);
                string standIn=Path.Combine(root,"receipt-python.exe");
                byte[] bytes=File.ReadAllBytes(Assembly.GetExecutingAssembly().Location);
                using(var stream=storage.CreateFile(standIn)) stream.Write(bytes,0,bytes.Length);
                var environment=new Dictionary<string,string> {
                    {"AMPLIFIER_SETUP_RECEIPT_ROOT",root},{"AMPLIFIER_SETUP_RECEIPT_PYTHON",python},
                    {"AMPLIFIER_SETUP_RECEIPT_FIXTURE",fixture},{"AMPLIFIER_SETUP_RECEIPT_ACTION",action}
                };
                Exception failure=null;
                InstallerContext(storage,"child-",()=>{
                    try { InvokeInstaller("AdoptExisting",standIn,root,environment); }
                    catch(Exception error) { failure=error; }
                });
                if(action=="adopt") {
                    Need(failure==null && File.ReadAllText(receipt)==ReceiptAdopted,"actual adoption wrapper delegates and re-pins the receipt");
                    storage.Validate();
                    Need(Refused(()=>File.Delete(receipt)),"successful adoption wrapper restores immutable receipt pin");
                } else {
                    Need(failure!=null,"actual adoption wrapper retains child failure");
                    Need(File.ReadAllText(Path.Combine(root,"child-1.stderr.txt")).Contains("synthetic canonical adoption failure"),
                        "actual child failure keeps its private diagnostic before re-pin");
                    var diagnostic=new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(
                        File.ReadAllText(Path.Combine(root,"child-1.failure.json")));
                    Need(Convert.ToInt32(diagnostic["exitCode"])==23,"actual child failure keeps original exit status");
                    if(action=="fail") {
                        Need(failure.Message.Contains("Bootstrap child failed") && File.ReadAllText(receipt)==ReceiptOriginal,
                            "child failure and canonical rollback survive successful re-pin");
                        storage.Validate();
                        Need(Refused(()=>File.Delete(receipt)),"exception unwind restores immutable receipt pin");
                    } else {
                        var aggregate=failure as AggregateException;
                        Need(aggregate!=null && aggregate.Flatten().InnerExceptions.Count==2,
                            "child and re-pin failures are both retained");
                        Need(aggregate.Flatten().InnerExceptions.Any(error=>error.Message.Contains("Bootstrap child failed")),
                            "double failure does not replace the child exception");
                        Need(aggregate.Flatten().InnerExceptions.Any(error=>error is System.ComponentModel.Win32Exception ||
                            error is IOException),"double failure retains private receipt re-pin refusal");
                        Need(Refused(()=>storage.Validate()),"an unresolved receipt replacement cannot validate");
                        Need(Refused(()=>PrivateText(storage,"must-not-write","x")),"failed re-pin fences later writes");
                    }
                }
                Need(File.ReadAllText(Path.Combine(root,"install.log")).StartsWith("original log\r\n"),
                    "actual adoption child appends without replacing old log bytes");
                Need(Refused(()=>Directory.Move(root,root+"-moved")),"adoption wrapper keeps root pin");
                Need(Refused(()=>File.Delete(standIn)),"adoption wrapper keeps its executable pin");
            }
        }
        static Dictionary<string,object> ReceiptChecks(string work, string python, string fixture) {
            Need(Path.IsPathRooted(python) && File.Exists(python) && Path.IsPathRooted(fixture) && File.Exists(fixture),
                "exact existing Python and fixture selected for canonical writer");
            using(var storage=new InstallStorage(work,"ReceiptLease")) {
                string root=storage.Root, receipt=Path.Combine(root,"consumer-install.json");
                ReceiptFiles(storage); storage.HoldFile(receipt,false);
                // Match normal setup's namespace-write policy. Neither the lease
                // nor these tests enable DELETE sharing on any directory.
                storage.EnableToolWrites(root);
                PrivateText(storage,"sibling.exe","pinned executable"); storage.TrustExecutable(Path.Combine(root,"sibling.exe"));
                PrivateText(storage,"host.zip","pinned archive"); storage.HoldFile(Path.Combine(root,"host.zip"),false);
                PrivateText(storage,"unheld.txt","unheld");
                PrivateText(storage,"install.log","old log\r\n"); storage.HoldFile(Path.Combine(root,"install.log"),true);
                ReceiptAttempts(ReceiptCall(python,fixture,root,"roundtrip"),false,ReceiptOriginal);
                foreach(string rejected in new[]{root,Path.Combine(root,"unheld.txt"),Path.Combine(root,"install.log"),
                                                 Path.Combine(work,"outside.json")})
                    Need(Refused(()=>{ using(storage.ReplaceableFile(rejected)) {} }),"lease refuses a nonheld immutable private file");
                using(storage.ReplaceableFile(receipt)) {
                    Need(Refused(()=>{ using(storage.ReplaceableFile(receipt)) {} }),"nested lease of the same receipt is refused");
                    Need(Refused(()=>storage.Validate()),"active delegated replacement is not final validation");
                    ReceiptAttempts(ReceiptCall(python,fixture,root,"roundtrip"),true,ReceiptOriginal);
                    foreach(string held in new[]{"sibling.exe","host.zip","receipt-fixture.json"})
                        Need(Refused(()=>File.Delete(Path.Combine(root,held))),"receipt lease keeps sibling pin: "+held);
                    Need(Refused(()=>Directory.Move(root,root+"-moved")),"receipt lease keeps root directory pin");
                }
                storage.Validate();
                ReceiptAttempts(ReceiptCall(python,fixture,root,"roundtrip"),false,ReceiptOriginal);
                try {
                    using(storage.ReplaceableFile(receipt)) {
                        ReceiptCall(python,fixture,root,"adopt");
                        throw new InvalidOperationException("synthetic caller failure");
                    }
                } catch(InvalidOperationException error) { Need(error.Message=="synthetic caller failure","original caller exception survives unwind"); }
                storage.Validate();
                Need(File.ReadAllText(receipt)==ReceiptAdopted && Refused(()=>File.Delete(receipt)),"unwind re-pins the replacement identity");
            }
            // Never accept a missing, foreign-accessible or multiply-linked
            // replacement as the newly immutable receipt.
            foreach(string damage in new[]{"Missing","Acl","Hardlink"}) {
                using(var storage=new InstallStorage(work,"Receipt"+damage)) {
                    string root=storage.Root, receipt=Path.Combine(root,"consumer-install.json");
                    ReceiptFiles(storage); storage.HoldFile(receipt,false); storage.EnableToolWrites(root);
                    var saved=File.GetAccessControl(receipt);
                    var lease=storage.ReplaceableFile(receipt);
                    if(damage=="Missing") ReceiptCall(python,fixture,root,"remove-fail",23);
                    else if(damage=="Acl") {
                        var changed=File.GetAccessControl(receipt);
                        changed.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.BuiltinUsersSid,null),
                            FileSystemRights.Modify,AccessControlType.Allow));
                        File.SetAccessControl(receipt,changed);
                    } else {
                        using(var process=Process.Start(new ProcessStartInfo("cmd.exe","/d /c mklink /H \""+
                            Path.Combine(root,"receipt-link")+"\" \""+receipt+"\"") {UseShellExecute=false,CreateNoWindow=true,
                            RedirectStandardOutput=true,RedirectStandardError=true})) {
                            if(!process.WaitForExit(10000)) { process.Kill(); process.WaitForExit(); throw new Exception("Owned hardlink fixture timed out."); }
                            Need(process.ExitCode==0,"owned hardlink fixture created without elevation");
                        }
                    }
                    Need(Refused(()=>lease.Dispose()),"unsafe receipt re-pin is refused: "+damage);
                    Need(Refused(()=>storage.Validate()),"unsafe re-pin remains unresolved: "+damage);
                    Need(Refused(()=>PrivateText(storage,"must-not-write","x")),"unsafe re-pin fences later write: "+damage);
                    if(damage=="Acl") File.SetAccessControl(receipt,saved);
                }
            }
            foreach(var pair in new[]{new[]{"adopt","ReceiptAdopt"},new[]{"fail","ReceiptChildFailure"},
                                      new[]{"remove-fail","ReceiptDoubleFailure"}})
                AdoptionChildCheck(work,python,fixture,pair[0],pair[1]);

            string recovery=Make(work,"ReceiptRecovery");
            string standIn=Path.Combine(recovery,"receipt-python.exe");
            using(var storage=new InstallStorage(work,"ReceiptRecovery",true)) {
                ReceiptFiles(storage); PrivateText(storage,"install.log","earlier setup log\r\n");
                PrivateText(storage,"child-1.stderr.txt","earlier child failure");
                // Setup's Child validates its executable and all its ancestors.
                // Hosted Python is in a shared toolcache, unlike setup's private
                // Python. Use the same privately created adapter as adoption;
                // it still invokes the exact canonical Python writer below.
                byte[] bytes=File.ReadAllBytes(Assembly.GetExecutingAssembly().Location);
                using(var stream=storage.CreateFile(standIn)) stream.Write(bytes,0,bytes.Length);
            }
            // Reopen through Setup's actual Existing owner, then prepare its
            // actual recovery log before either child. No recovery window opens.
            using(var storage=(InstallStorage)InvokeInstaller("Existing",recovery)) {
                string log=Path.Combine(recovery,"install.log"), prefix=null;
                Need(Refused(()=>{ using(var stream=storage.OpenAppend(log)) {} }),"existing log must be pinned mutable before append");
                InstallerContext(storage,"child-",()=>{
                    InvokeInstaller("PrepareAdoptionRecovery",recovery);
                    var field=typeof(NativeInstaller).GetField("ChildPrefix",BindingFlags.Static|BindingFlags.NonPublic);
                    prefix=(string)field.GetValue(null);
                    Need(System.Text.RegularExpressions.Regex.IsMatch(prefix,"^recovery-[a-f0-9]{32}-$"),
                        "actual recovery uses a unique diagnostic prefix");
                    var environment=new Dictionary<string,string> {
                        {"AMPLIFIER_SETUP_RECEIPT_ROOT",recovery},{"AMPLIFIER_SETUP_RECEIPT_PYTHON",python},
                        {"AMPLIFIER_SETUP_RECEIPT_FIXTURE",fixture},{"AMPLIFIER_SETUP_RECEIPT_ACTION","observe"}
                    };
                    string[] args={"-B","-I","-m","amplifier_web.windows_consumer_adoption","--root",recovery,"--observe"};
                    InvokeInstaller("Child",standIn,args,environment);
                    Need(File.ReadAllText(Path.Combine(recovery,"consumer-install.json"))==ReceiptOriginal &&
                        File.ReadAllText(log).Contains("child exit 0"),"passive recovery observation appends before namespace-write permission");
                    // Match the real rollback branch after explicit consent:
                    // allow private namespace writes, still deny DELETE sharing.
                    storage.EnableToolWrites(recovery);
                    args=new[]{"-B","-I","-m","amplifier_web.windows_consumer_adoption","--root",recovery,
                        "--rollback","--operation-id","synthetic-receipt-recovery"};
                    environment["AMPLIFIER_SETUP_RECEIPT_ACTION"]="roundtrip";
                    var result=(string)InvokeInstaller("Child",standIn,args,environment);
                    ReceiptAttempts(new JavaScriptSerializer().Deserialize<Dictionary<string,object>>(result),true,ReceiptOriginal);
                    environment["AMPLIFIER_SETUP_RECEIPT_ACTION"]="fail";
                    Need(Refused(()=>InvokeInstaller("Child",standIn,args,environment)),"recovery preserves failed child status");
                    InvokeInstaller("PrepareAdoptionRecovery",recovery);
                    Need((string)field.GetValue(null)!=prefix,"another recovery attempt never reuses its prior diagnostic prefix");
                });
                storage.Validate();
                Need(File.ReadAllText(log).StartsWith("earlier setup log\r\n") && File.ReadAllText(log).Contains("child exit 23"),
                    "reopened recovery appends actual child exit to original log");
                Need(File.ReadAllText(Path.Combine(recovery,"child-1.stderr.txt"))=="earlier child failure",
                    "recovery preserves earlier child diagnostics");
                Need(File.ReadAllText(Path.Combine(recovery,prefix+"3.stderr.txt")).Contains("synthetic canonical adoption failure"),
                    "recovery writes a distinct private child diagnostic");
                Need(Refused(()=>Directory.Move(recovery,recovery+"-moved")),"recovery keeps existing private root pin");
                Need(Refused(()=>File.Delete(standIn)),"recovery keeps its private executable pin");
            }
            return new Dictionary<string,object>{{"canonicalChild",true},{"originalSharingFailure",true},
                {"replacementAndRollback",true},{"otherPinsPreserved",true},{"unsafeReplacementRefused",true},
                {"childFailureRetained",true},{"doubleFailureRetained",true},{"recoveryLog",true}};
        }
        static void Junction(string link, string target) {
            var process=Process.Start(new ProcessStartInfo("cmd.exe","/d /c mklink /J \""+link+"\" \""+target+"\"") {
                UseShellExecute=false,CreateNoWindow=true});
            process.WaitForExit();
            Need(process.ExitCode==0,"junction created");
        }
        static void FileLink(string link, string target) {
            // A symbolic link to a file. Windows creates one for an elevated
            // account (a hosted runner's) or with Developer Mode on.
            var process=Process.Start(new ProcessStartInfo("cmd.exe","/d /c mklink \""+link+"\" \""+target+"\"") {
                UseShellExecute=false,CreateNoWindow=true});
            process.WaitForExit();
            Need(process.ExitCode==0,"file link created (this needs an elevated account or Developer Mode)");
        }
        static void Unlistable(string folder, bool on) {
            // A folder that Windows refuses to list for this account: one deny
            // entry for the right to list it, added and taken away again.
            var security=Directory.GetAccessControl(folder);
            FileSystemAccessRule rule;
            using(var identity=WindowsIdentity.GetCurrent())
                rule=new FileSystemAccessRule(identity.User,FileSystemRights.ListDirectory,AccessControlType.Deny);
            if(on) security.AddAccessRule(rule); else security.RemoveAccessRule(rule);
            Directory.SetAccessControl(folder,security);
        }
        static void Unreadable(string file, bool on) {
            // A file whose attributes Windows refuses to read for this account:
            // one deny entry for that right, added and taken away again. Windows
            // still gives the attributes to an account that can list the folder,
            // so the case also makes the folder unlistable.
            var security=File.GetAccessControl(file);
            FileSystemAccessRule rule;
            using(var identity=WindowsIdentity.GetCurrent())
                rule=new FileSystemAccessRule(identity.User,FileSystemRights.ReadAttributes,AccessControlType.Deny);
            if(on) security.AddAccessRule(rule); else security.RemoveAccessRule(rule);
            File.SetAccessControl(file,security);
        }
        static void OpenToOthers(string folder) {
            var security=Directory.GetAccessControl(folder);
            security.AddAccessRule(new FileSystemAccessRule(new SecurityIdentifier(WellKnownSidType.BuiltinUsersSid,null),
                FileSystemRights.Modify,AccessControlType.Allow));
            Directory.SetAccessControl(folder,security);
        }
        static void Clean(string folder) {
            foreach(string entry in Directory.GetFileSystemEntries(folder)) {
                var attributes=File.GetAttributes(entry);
                if((attributes&FileAttributes.Directory)==0) { File.SetAttributes(entry,FileAttributes.Normal); File.Delete(entry); }
                else if((attributes&FileAttributes.ReparsePoint)!=0) Directory.Delete(entry,false);
                else Clean(entry);
            }
            Directory.Delete(folder,false);
        }
        static int StandIn(string[] args) {
            // This test program in place of the installation's Python, for the
            // second setup run. It accepts only the exact arguments that setup
            // gives, and ends with the exit code that the test asked for.
            string root=Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_TEST_ROOT");
            bool integrate=args.Length==7;
            string[] expected=integrate
                ? new[]{"-I","-B","-m","amplifier_web.windows_consumer","--root",root,"--integrate"}
                : new[]{"-B","-I","-m","amplifier_web.windows_consumer","--root",root};
            if(root==null || args.Length!=expected.Length) return 9;
            for(int index=0;index<args.Length;index++) if(args[index]!=expected[index]) return 9;
            int wait, code;
            // Which of setup's two commands ran, for the case to read.
            string ran=Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_TEST_RAN");
            if(ran!=null) File.AppendAllText(ran,integrate?"entries,":"start,");
            if(Int32.TryParse(Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_TEST_WAIT_MS"),out wait)) Thread.Sleep(wait);
            if(integrate) Console.WriteLine("{\"startMenu\":true}");
            return Int32.TryParse(Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_TEST_EXIT"),out code)?code:0;
        }
        static int Window(string root, bool listed, bool start) {
            // Setup's second-run window on a thread of its own, as setup's entry
            // runs it. A window that does not close by itself fails the case.
            int result=-1;
            var thread=new Thread(()=>{ result=NativeInstaller.SecondRun(root,listed,start,false); });
            thread.IsBackground=true; thread.SetApartmentState(ApartmentState.STA); thread.Start();
            return thread.Join(45000)?result:-2;
        }
        static Dictionary<string,object> MaintenanceEntryChecks(string work) {
            // The same listed-state observation and second-run window used
            // after maintenance's explicit Start choice. Only scratch records
            // and this fixture's command stand-in are used; no shell integration.
            byte[] self=File.ReadAllBytes(Assembly.GetExecutingAssembly().Location);
            string root;
            using(var storage=new InstallStorage(work,"MaintenanceEntries")) {
                root=storage.Root;
                string scripts=Path.Combine(root,"tools","amplifier-unified","Scripts");
                storage.EnsureDirectory(scripts); storage.EnsureDirectory(Path.Combine(root,"workspace"));
                foreach(string name in new[]{"python.exe","pythonw.exe"})
                    using(var stream=storage.CreateFile(Path.Combine(scripts,name))) stream.Write(self,0,self.Length);
                PrivateText(storage,NativeInstaller.Complete,"{}");
            }
            string folder=Make(work,"RecordedEntries"), link=Path.Combine(folder,"Amplifier Unified.lnk"),
                receipt=Path.Combine(root,"consumer-shell.json"), ran=Path.Combine(work,"maintenance-entries-ran.txt");
            var json=new JavaScriptSerializer();
            string installed=json.Serialize(new Dictionary<string,object>{{"status","installed"},{"folder",folder}});
            string[] names={"AMPLIFIER_SETUP_TEST_ROOT","AMPLIFIER_SETUP_TEST_EXIT",
                "AMPLIFIER_SETUP_TEST_WAIT_MS","AMPLIFIER_SETUP_TEST_RAN"};
            var previous=names.ToDictionary(name=>name,name=>Environment.GetEnvironmentVariable(name));
            try {
                Environment.SetEnvironmentVariable(names[0],root);
                Environment.SetEnvironmentVariable(names[1],"0");
                Environment.SetEnvironmentVariable(names[2],null);
                Environment.SetEnvironmentVariable(names[3],ran);
                Need(!NativeInstaller.Listed(root),"maintenance absent receipt is not listed");
                Need(Window(root,NativeInstaller.Listed(root),true)==0 && File.ReadAllText(ran)=="entries,start,",
                    "maintenance absent receipt adds entries before starting");
                File.WriteAllText(receipt,installed); File.Delete(ran);
                Need(!NativeInstaller.Listed(root),"maintenance installed receipt needs its recorded launch link");
                Need(Window(root,NativeInstaller.Listed(root),true)==0 && File.ReadAllText(ran)=="entries,start,",
                    "maintenance missing link adds entries before starting");
                File.WriteAllText(link,"synthetic shortcut"); File.Delete(ran);
                Need(NativeInstaller.Listed(root),"maintenance legacy receipt and link are listed");
                File.Move(link,Path.Combine(folder,"Amplifier.lnk")); link=Path.Combine(folder,"Amplifier.lnk");
                Need(NativeInstaller.Listed(root),"maintenance Amplifier receipt and link are listed");
                Need(Window(root,NativeInstaller.Listed(root),true)==0 && File.ReadAllText(ran)=="start,",
                    "maintenance start keeps installed entries and succeeds");
                Environment.SetEnvironmentVariable(names[1],"23"); File.Delete(ran);
                Need(Window(root,NativeInstaller.Listed(root),true)==1 && File.ReadAllText(ran)=="start,",
                    "maintenance start preserves a launcher failure");
                Need(File.ReadAllText(receipt)==installed && File.ReadAllText(link)=="synthetic shortcut",
                    "maintenance entry read and start preserve the recorded entries");
                Environment.SetEnvironmentVariable(names[1],"0");
                foreach(string row in new[]{"null","{}","not JSON",
                    json.Serialize(new Dictionary<string,object>{{"status","removed"},{"folder",folder}}),
                    json.Serialize(new Dictionary<string,object>{{"status","preparing"},{"folder",folder}}),
                    json.Serialize(new Dictionary<string,object>{{"status","installed"},{"folder",folder+"-missing"}})}) {
                    File.WriteAllText(receipt,row); File.Delete(ran);
                    Need(!NativeInstaller.Listed(root),"maintenance noninstalled or unreadable receipt is not listed");
                    Need(Window(root,NativeInstaller.Listed(root),true)==0 && File.ReadAllText(ran)=="entries,start,",
                        "maintenance unlisted receipt adds entries before starting");
                }
                Environment.SetEnvironmentVariable(names[1],"23"); File.Delete(ran);
                Need(Window(root,NativeInstaller.Listed(root),false)==1 && File.ReadAllText(ran)=="entries,",
                    "maintenance failed entries remain a failure without a start");
            } finally {
                foreach(string name in names) Environment.SetEnvironmentVariable(name,previous[name]);
            }
            return new Dictionary<string,object>{{"installedEntriesKept",true},{"missingEntriesAdded",true},
                {"unlistedReceipts",6},{"launcherFailureRetained",true},{"entryFailureRetained",true},
                {"receiptAndLinkUnchanged",true}};
        }
        static int ClosedEarly(string root) {
            // The person closes setup's window while setup only waits for the
            // launcher. A request that comes before that is refused; ask again.
            int result=-1;
            var thread=new Thread(()=>{ result=NativeInstaller.SecondRun(root,true,true,false); });
            thread.IsBackground=true; thread.SetApartmentState(ApartmentState.STA); thread.Start();
            Thread.Sleep(1500);
            for(int attempt=0;attempt<12 && !thread.Join(500);attempt++) {
                try {
                    if(System.Windows.Forms.Application.OpenForms.Count>0) {
                        var form=System.Windows.Forms.Application.OpenForms[0];
                        form.BeginInvoke(new Action(form.Close));
                    }
                } catch(Exception) {}
            }
            return thread.Join(1000)?result:-2;
        }
        static int Account() {
            // What setup's own code reads for the account that runs this program:
            // its elevation, the state of its real installation folder and its
            // sign-in task. It only reads. It creates and changes nothing.
            string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string root=Path.Combine(local,NativeInstaller.RootName), folder, program;
            try { InstallStorage.Check(local); folder=NativeInstaller.RootState(root); }
            catch(Exception) { folder="refused"; }
            string task=NativeInstaller.SignInTask(out program);
            Console.WriteLine("{\"elevation\":\""+NativeInstaller.Elevation()+"\",\"folder\":\""+folder+
                "\",\"signInTask\":\""+task+"\",\"taskProgramExists\":"+(program!=null?"true":"false")+
                ",\"folderLength\":"+root.Length+",\"folderLimit\":"+NativeInstaller.MaxRootLength+"}");
            return 0;
        }
        static int Main(string[] args) {
            if(Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_RECEIPT_ROOT")!=null) {
                try { return ReceiptStandIn(args); }
                catch(Exception error) { Console.Error.WriteLine("Receipt stand-in refused: "+error.GetType().Name); return 9; }
            }
            // Only a stand-in inherits this value: the checks below set it, and
            // nothing sets it for the checks themselves. Any other arguments end
            // the stand-in with 9; they never run the checks a second time.
            if(Environment.GetEnvironmentVariable("AMPLIFIER_SETUP_TEST_ROOT")!=null) return StandIn(args);
            if(args.Length==1 && args[0]=="--account") return Account();
            string original=null, receiptPython=null, receiptFixture=null;
            bool receiptOnly=false, directoryOnly=false, entriesOnly=false;
            for(int index=0;index<args.Length;index++) {
                if(args[index]=="--receipt-handoff") { if(receiptOnly) return 9; receiptOnly=true; continue; }
                if(args[index]=="--maintenance-directory-custody") { if(directoryOnly) return 9; directoryOnly=true; continue; }
                if(args[index]=="--maintenance-entries") { if(entriesOnly) return 9; entriesOnly=true; continue; }
                if(index+1>=args.Length) return 9;
                string name=args[index++], value=Path.GetFullPath(args[index]);
                if(name=="--archive" && original==null) original=value;
                else if(name=="--receipt-python" && receiptPython==null) receiptPython=value;
                else if(name=="--receipt-fixture" && receiptFixture==null) receiptFixture=value;
                else return 9;
            }
            if((receiptPython==null)!=(receiptFixture==null) || (receiptOnly && directoryOnly) ||
                (entriesOnly && (receiptOnly || directoryOnly || original!=null)) ||
                ((receiptOnly || directoryOnly) && (receiptPython==null || original!=null))) return 9;
            string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string work=Path.Combine(local,"Temp","amplifier-setup-test-"+Guid.NewGuid().ToString("N").Substring(0,8));
            Directory.CreateDirectory(work);
            string outcome="unknown", task="unknown", plain="unknown", reached="unknown",
                elevation=directoryOnly || entriesOnly?"not-requested":NativeInstaller.Elevation();
            var report=new Dictionary<string,object>{{"ok",false},{"elevation",elevation},{"stage","archive"}};
            try {
                if(entriesOnly) {
                    report["stage"]="maintenance entries";
                    report["maintenanceEntries"]=MaintenanceEntryChecks(work);
                }
                if(receiptPython!=null && !entriesOnly) {
                    if(!receiptOnly) {
                        report["stage"]="maintenance directory custody";
                        report["maintenanceDirectoryCustody"]=DirectoryCustodyChecks(work,receiptPython,receiptFixture);
                    }
                    if(!directoryOnly) {
                        report["stage"]="receipt handoff and recovery log";
                        report["receiptHandoff"]=ReceiptChecks(work,receiptPython,receiptFixture);
                    }
                }
                if(!receiptOnly && !directoryOnly && !entriesOnly) {
                // The fixed folder: short, and the same on every run.
                Need(NativeInstaller.RootName=="Amplifier" && NativeInstaller.MaxRootLength==59,"folder constants");
                Need(NativeInstaller.SourceStore=="s" && NativeInstaller.EarlierSourceStore=="source-store","source store folder names");
                InstallStorage.Check(work);
                report["archive"]=ArchiveChecks(work,original);
                report["stage"]="failure diagnostics";
                FailureChecks(work);
                report["failureDiagnostics"]=true;
                MaintenanceChecks(work);
                report["packagedMaintenanceRoutes"]=true;
                report["maintenanceEntries"]=MaintenanceEntryChecks(work);
                report["stage"]="existing native checks";

                // Folder states, in a folder that this person owns privately.
                string root=Path.Combine(work,"Amplifier");
                Need(NativeInstaller.RootState(root)=="absent","absent");
                File.WriteAllText(root,"a file, not a folder");
                Need(NativeInstaller.RootState(root)=="foreign","a file is foreign");
                File.Delete(root);
                Need(Make(work,"Amplifier")==root,"fixed folder name");
                Need(Refused(()=>Make(work,"Amplifier")),"an existing folder is never adopted for writing");
                Need(NativeInstaller.RootState(root)=="unfinished","an empty private folder is removable");
                File.WriteAllText(Path.Combine(root,"other.txt"),"another product's file");
                Need(NativeInstaller.RootState(root)=="foreign","content without setup's marker is foreign");
                File.WriteAllText(Path.Combine(root,NativeInstaller.Started),"{}");
                Need(NativeInstaller.RootState(root)=="unfinished","started marker");
                Directory.CreateDirectory(Path.Combine(root,"app"));
                Need(NativeInstaller.RootState(root)=="unfinished","empty data folders are not use");
                // Component sources are app data under both store folder names.
                foreach(string store in new[]{NativeInstaller.SourceStore,NativeInstaller.EarlierSourceStore}) {
                    Directory.CreateDirectory(Path.Combine(root,store));
                    Need(NativeInstaller.RootState(root)=="unfinished","an empty source store is not use: "+store);
                    File.WriteAllText(Path.Combine(root,store,"object"),"component source");
                    Need(NativeInstaller.RootState(root)=="damaged","component sources without a completion record: "+store);
                    File.Delete(Path.Combine(root,store,"object")); Directory.Delete(Path.Combine(root,store));
                }
                Need(NativeInstaller.RootState(root)=="unfinished","the store folders are gone again");
                File.WriteAllText(Path.Combine(root,"app","settings.yaml"),"a person's settings");
                Need(NativeInstaller.RootState(root)=="damaged","app data without a completion record");
                Need(Refused(()=>NativeInstaller.RemoveUnfinished(root)) && File.Exists(Path.Combine(root,"app","settings.yaml")),
                    "a folder with app data is never removed");
                File.WriteAllText(Path.Combine(root,NativeInstaller.Complete),"{}");
                Need(NativeInstaller.RootState(root)=="installed","complete marker wins");
                Need(Refused(()=>NativeInstaller.RemoveUnfinished(root)) && File.Exists(Path.Combine(root,"app","settings.yaml")),
                    "an installation is never removed");
                // A finished installation has no started marker. If its completion
                // record is ever lost it is foreign, not removable.
                File.Delete(Path.Combine(root,NativeInstaller.Started)); File.Delete(Path.Combine(root,NativeInstaller.Complete));
                Need(NativeInstaller.RootState(root)=="foreign","lost completion record does not make it removable");

                // Markers count only in a folder that no other account can change.
                string planted=Make(work,"Planted");
                File.WriteAllText(Path.Combine(planted,NativeInstaller.Started),"{}");
                File.WriteAllText(Path.Combine(planted,"keep.txt"),"keep");
                Need(NativeInstaller.RootState(planted)=="unfinished","private folder with marker");
                OpenToOthers(planted);
                Need(NativeInstaller.RootState(planted)=="foreign","a folder that other accounts can change is foreign");
                Need(Refused(()=>NativeInstaller.RemoveUnfinished(planted)) && File.Exists(Path.Combine(planted,"keep.txt")),
                    "and it is never removed");
                // A folder that an ordinary program created. On an elevated sign-in
                // its owner is the administrators group, not this person.
                string ordinary=Path.Combine(work,"Ordinary"); Directory.CreateDirectory(ordinary);
                File.WriteAllText(Path.Combine(ordinary,NativeInstaller.Started),"{}");
                plain=NativeInstaller.RootState(ordinary);
                Need(plain=="foreign" || plain=="unfinished","ordinary folder state");

                // The folder itself must not be a link: its target is never touched.
                string target=Make(work,"Target");
                File.WriteAllText(Path.Combine(target,NativeInstaller.Started),"{}");
                File.WriteAllText(Path.Combine(target,"keep.txt"),"keep");
                string link=Path.Combine(work,"Linked"); Junction(link,target);
                Need(NativeInstaller.RootState(link)=="foreign","a link in place of the folder is foreign");
                Need(Refused(()=>NativeInstaller.RemoveUnfinished(link)) && File.ReadAllText(Path.Combine(target,"keep.txt"))=="keep",
                    "a link's target is never removed");

                // Removal of setup's own unfinished folder: read-only files, a path
                // beyond the ordinary limit, a link inside it, and its saved log.
                string outside=Path.Combine(work,"outside"); Directory.CreateDirectory(outside);
                string kept=Path.Combine(outside,"kept.txt"); File.WriteAllText(kept,"keep");
                string tree=Make(work,"Tree");
                File.WriteAllText(Path.Combine(tree,NativeInstaller.Started),"{}");
                PrivateText(tree,"install.log","stage: child exit 1\r\n");
                string locked=Path.Combine(tree,"read-only.txt"); File.WriteAllText(locked,"x");
                File.SetAttributes(locked,FileAttributes.ReadOnly|FileAttributes.System);
                string deep=Path.Combine(tree,"tools");
                Directory.CreateDirectory(deep);
                while(deep.Length<330) { deep=Path.Combine(deep,new string('d',40)); Directory.CreateDirectory(Long(deep)); }
                File.WriteAllText(Long(Path.Combine(deep,"deep.txt")),"x");
                Junction(Path.Combine(tree,"junction"),outside);
                Need(File.Exists(Path.Combine(tree,"junction","kept.txt")),"junction reaches its target");
                NativeInstaller.Diagnostics=null;
                NativeInstaller.RemoveUnfinished(tree);
                Need(!Directory.Exists(tree),"unfinished folder removed");
                Need(File.ReadAllText(kept)=="keep","a link's target survives");
                string log=NativeInstaller.Diagnostics;
                Need(log!=null && log.StartsWith(Path.Combine(work,"AmplifierSetupLog-"),StringComparison.OrdinalIgnoreCase) &&
                    File.ReadAllText(Path.Combine(log,"install.log")).StartsWith("stage:"),"log kept in a new private folder");
                var owner=new DirectoryInfo(log).GetAccessControl().GetOwner(typeof(SecurityIdentifier));
                using(var identity=WindowsIdentity.GetCurrent()) Need(owner.Equals(identity.User),"the log folder belongs to this person");
                Clean(log);

                // A removal that stops part-way keeps the marker, so the next setup
                // run still recognizes the folder as its own unfinished work.
                string partial=Make(work,"Partial");
                File.WriteAllText(Path.Combine(partial,NativeInstaller.Started),"{}");
                File.WriteAllText(Path.Combine(partial,"a-first.txt"),"x");
                using(new FileStream(Path.Combine(partial,"z-in-use.txt"),FileMode.Create,FileAccess.Write,FileShare.None))
                    Need(Refused(()=>NativeInstaller.RemoveUnfinished(partial)),"removal stops at a file in use");
                Need(!File.Exists(Path.Combine(partial,"a-first.txt")) && NativeInstaller.RootState(partial)=="unfinished","marker is removed last");
                NativeInstaller.RemoveUnfinished(partial);
                Need(!Directory.Exists(partial),"second removal completes");
                Need(Refused(()=>NativeInstaller.RemoveUnfinished("C:\\")),"a drive root is never removed");
                Need(Refused(()=>NativeInstaller.RemoveUnfinished("\\\\server\\share\\folder")),"a network path is never removed");

                // Opening an installation: checked again and held at the moment of use.
                string installed, program;
                using(var storage=new InstallStorage(work,"Installed")) {
                    installed=storage.Root;
                    string scripts=Path.Combine(installed,"tools","amplifier-unified","Scripts");
                    storage.EnsureDirectory(scripts);
                    program=Path.Combine(scripts,"pythonw.exe");
                    using(var stream=storage.CreateFile(program)) stream.WriteByte(77);
                    using(var stream=storage.CreateFile(Path.Combine(installed,NativeInstaller.Complete))) stream.WriteByte(123);
                }
                using(NativeInstaller.PinInstalled(installed,program))
                    Need(Refused(()=>Directory.Move(installed,installed+"-moved")),"the folder cannot be replaced while its program starts");
                Directory.Move(installed,installed+"-moved"); Directory.Move(installed+"-moved",installed);
                File.Delete(Path.Combine(installed,NativeInstaller.Complete));
                Need(Refused(()=>NativeInstaller.PinInstalled(installed,program)),"only a finished installation is opened");

                // The second setup run: its two steps and its window, with this test
                // program in place of the installation's Python. Nothing is installed.
                // Every case here ends without a message.
                byte[] self=File.ReadAllBytes(Assembly.GetExecutingAssembly().Location);
                string second, empty;
                using(var storage=new InstallStorage(work,"Second")) {
                    second=storage.Root;
                    string scripts=Path.Combine(second,"tools","amplifier-unified","Scripts");
                    storage.EnsureDirectory(scripts); storage.EnsureDirectory(Path.Combine(second,"workspace"));
                    foreach(string name in new[]{"python.exe","pythonw.exe"})
                        using(var stream=storage.CreateFile(Path.Combine(scripts,name))) stream.Write(self,0,self.Length);
                    using(var stream=storage.CreateFile(Path.Combine(second,NativeInstaller.Complete))) stream.WriteByte(123);
                }
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_ROOT",second);
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_EXIT","0");
                Need(NativeInstaller.AddEntries(second),"entries step: the program got setup's exact arguments and ended with 0");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_WAIT_MS","1500");
                var clock=Stopwatch.StartNew();
                int shown=Window(second,true,true);
                Need(shown==0 && clock.ElapsedMilliseconds>=1400,"second run with entries: setup waits for the launcher, then the window closes (result "+shown+")");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_WAIT_MS",null);
                // The stand-in writes which of setup's two commands ran.
                string ran=Path.Combine(work,"ran.txt");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_RAN",ran);
                shown=Window(second,false,true);
                Need(shown==0 && File.ReadAllText(ran)=="entries,start,","second run without entries: added, started, closed (result "+shown+")");
                // Without a start (setup's look found an entry with the
                // journal's name): the entries step only. No launcher starts,
                // and no message box is shown (one would keep the window open,
                // and the case would fail). The result says whether the entries
                // were added.
                File.Delete(ran);
                shown=Window(second,false,false);
                Need(shown==0 && File.ReadAllText(ran)=="entries,","second run without a start: the entries are added and no launcher starts (result "+shown+")");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_EXIT","1");
                File.Delete(ran);
                shown=Window(second,false,false);
                Need(shown==1 && File.ReadAllText(ran)=="entries,","second run without a start: a failed entries step is the result, with no message and no launcher (result "+shown+")");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_RAN",null);
                Need(!NativeInstaller.AddEntries(second),"entries step: a program that fails is a failure");
                shown=Window(second,true,true);
                Need(shown==1,"second run: the launcher's failure is setup's result, with no second message (result "+shown+")");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_EXIT","0");
                // The window is closed while the launcher still runs (10 seconds
                // here). Setup did not see the outcome: 1, although the launcher
                // will end with 0. Then wait for the stand-in to end.
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_WAIT_MS","10000");
                clock=Stopwatch.StartNew();
                shown=ClosedEarly(second);
                Need(shown==1 && clock.ElapsedMilliseconds<9000,"second run: the window closes on request while the launcher runs (result "+shown+")");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_WAIT_MS",null);
                while(clock.ElapsedMilliseconds<11500) Thread.Sleep(250);
                // Without the folder workspace: an uninstall with the delete choice
                // deletes it with the person's data, before its last message. Setup
                // starts the entries program with that folder as its working
                // folder, and Windows does not start a program whose working
                // folder is not there. (The program would end with 0 here.)
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_RAN",ran);
                File.Delete(ran);
                // The stand-in of the case before can still end: Windows keeps
                // its working folder until then.
                for(int attempt=0;attempt<40;attempt++) {
                    try { Directory.Delete(Path.Combine(second,"workspace")); break; }
                    catch(IOException) { Thread.Sleep(250); }
                }
                Need(!Directory.Exists(Path.Combine(second,"workspace")),"the folder workspace is gone");
                Need(!NativeInstaller.AddEntries(second) && !File.Exists(ran),"entries step: without the folder workspace the program is not started");
                // Only that folder made the difference.
                Directory.CreateDirectory(Path.Combine(second,"workspace"));
                Need(NativeInstaller.AddEntries(second) && File.ReadAllText(ran)=="entries,","entries step: with the folder workspace again the program is started");
                Environment.SetEnvironmentVariable("AMPLIFIER_SETUP_TEST_RAN",null);
                // A finished installation whose programs are missing: no start.
                using(var storage=new InstallStorage(work,"Empty")) {
                    empty=storage.Root;
                    storage.EnsureDirectory(Path.Combine(empty,"workspace"));
                    using(var stream=storage.CreateFile(Path.Combine(empty,NativeInstaller.Complete))) stream.WriteByte(123);
                }
                Need(!NativeInstaller.AddEntries(empty),"entries step: a missing program is a failure");
                Need(Refused(()=>NativeInstaller.StartApp(empty)),"start step: a missing launcher is refused");

                // The text for a finished installation whose launcher program is
                // missing. Only setup's own look at the folder chooses it.
                string left=Make(work,"Left");
                File.WriteAllText(Path.Combine(left,NativeInstaller.Complete),"{}");
                // The creation time, the write time and the attributes of a file. A
                // look changes none of them: the step after exit refuses a journal
                // whose creation time is later than its own start, and a record
                // that is read-only, hidden or a system file (`Later` and
                // `Get-Record` in amplifier_web/windows_removal.py). The case reads
                // these facts of a file before the first look that can reach it.
                Func<string,string> facts=one=>File.GetCreationTimeUtc(one).Ticks+","+File.GetLastWriteTimeUtc(one).Ticks+","+File.GetAttributes(one);
                string completeFacts=facts(Path.Combine(left,NativeInstaller.Complete));
                // The text that names no chats and no settings, for a folder.
                Func<string,string> bare=folder=>"Setup cannot open Amplifier. Setup found an installation record in this folder:\n"+folder+"\n\n"+
                    "Setup cannot find a program file that it needs to open Amplifier from that folder.\n\n"+
                    "Keep that folder. Setup deletes nothing in it. This version of setup cannot repair it.";
                string emptied="Setup cannot install Amplifier yet. Setup found an installation record in this folder:\n"+left+"\n\n"+
                    "Setup cannot find a program file that it needs to open Amplifier from that folder. "+
                    "Setup found no chats or settings in the folder. "+
                    "It does not change the folder, because the folder can hold files or folders that are not Amplifier's.\n\n"+
                    "Move or rename that folder. Then run this setup file again.";
                string journal=Path.Combine(left,NativeInstaller.Journal), notes=Path.Combine(left,"my notes.txt");
                string record="{\"schema\": 1, \"choice\": \"delete\", \"token\": \"0123456789abcdef0123456789abcdef\"}";
                Need(NativeInstaller.Journal=="unified-uninstall.json" && String.Join(",",NativeInstaller.Data)==
                    "shared,app,capture,ownership,import,workspace,export","uninstall's names");
                // The case's own list of the seven names. Its folders do not follow
                // setup's list, and the looks must leave setup's list as it is.
                string[] seven={"shared","app","capture","ownership","import","workspace","export"};
                Need(!NativeInstaller.Emptied(left) && NativeInstaller.Unopened(left)==bare(left),"no journal and no folder app: the text that names no chats and no settings");
                // What an uninstall with the delete choice leaves when the folder
                // holds a file of the person: that file, setup's record, the journal.
                File.WriteAllText(notes,"mine");
                string notesFacts=facts(notes);
                File.WriteAllText(journal,record);
                string journalFacts=facts(journal);
                Need(NativeInstaller.Emptied(left) && NativeInstaller.Unopened(left)==emptied,"a delete journal and no data: the text with the next step");
                Need(facts(journal)==journalFacts,"the first looks change no creation time, no write time and no attribute of the journal");
                // What stays when the last step did not finish: program files.
                Directory.CreateDirectory(Path.Combine(left,"unified-uninstall-last"));
                File.WriteAllText(Path.Combine(left,"unified-uninstall-last","python313.dll"),"program");
                Need(NativeInstaller.Unopened(left)==emptied,"program files that stayed are not data");
                // Each data name: an empty folder is not data; a folder with
                // anything in it, and a file of that name, are data.
                foreach(string name in seven) {
                    string entry=Path.Combine(left,name);
                    Directory.CreateDirectory(entry);
                    Need(NativeInstaller.Unopened(left)==emptied,"an empty data folder is not data: "+name);
                    Directory.CreateDirectory(Path.Combine(entry,"inner"));
                    Need(!NativeInstaller.Emptied(left) && NativeInstaller.Unopened(left)==bare(left),"a folder in a data folder is data: "+name);
                    Directory.Delete(Path.Combine(entry,"inner"));
                    File.WriteAllText(Path.Combine(entry,"kept.txt"),"data");
                    Need(NativeInstaller.Unopened(left)==bare(left),"a file in a data folder is data: "+name);
                    File.Delete(Path.Combine(entry,"kept.txt")); Directory.Delete(entry);
                    File.WriteAllText(entry,"data");
                    Need(NativeInstaller.Unopened(left)==bare(left),"a file with a data name is data: "+name);
                    File.Delete(entry);
                    Need(NativeInstaller.Unopened(left)==emptied,"without that entry: "+name);
                }
                // Another spelling of a data name. Windows gives that entry for the
                // path with the name's own spelling, and the look treats it like
                // any other entry. (The removal never examines such an entry and
                // counts the name as holding something.)
                string spelled=Path.Combine(left,"App"); Directory.CreateDirectory(spelled);
                Need(Directory.GetFileSystemEntries(left).Select(entry=>Path.GetFileName(entry)).Contains("App") &&
                    Directory.Exists(Path.Combine(left,"app")),"Windows gives the folder App for the path with app");
                Need(NativeInstaller.Unopened(left)==emptied,"an empty folder under another spelling of a data name is not data");
                File.WriteAllText(Path.Combine(spelled,"kept.txt"),"data");
                Need(NativeInstaller.Unopened(left)==bare(left),"a file in a folder under another spelling of a data name is data");
                File.Delete(Path.Combine(spelled,"kept.txt")); Directory.Delete(spelled);
                Need(NativeInstaller.Unopened(left)==emptied,"without the folder under another spelling");
                // A link with a data name counts as data, also when it leads to
                // an empty folder.
                string elsewhere=Path.Combine(work,"elsewhere"); Directory.CreateDirectory(elsewhere);
                Junction(Path.Combine(left,"app"),elsewhere);
                Need(NativeInstaller.Unopened(left)==bare(left),"a link with a data name is data");
                Directory.Delete(Path.Combine(left,"app"),false);
                Need(NativeInstaller.Unopened(left)==emptied,"without the link");
                // An empty data folder that Windows refuses to list is a doubt.
                string refused=Path.Combine(left,"shared"); Directory.CreateDirectory(refused);
                Unlistable(refused,true);
                Need(Refused(()=>Directory.GetFileSystemEntries(refused)),"Windows refuses to list the folder");
                Need(NativeInstaller.Unopened(left)==bare(left),"a data folder that Windows does not list is data");
                Unlistable(refused,false);
                Need(NativeInstaller.Unopened(left)==emptied,"the same folder, empty, when Windows lists it");
                Directory.Delete(refused);
                // A link with the journal's name is no journal, also when it leads
                // to a file that is one.
                File.Move(journal,Path.Combine(elsewhere,"journal.json"));
                FileLink(journal,Path.Combine(elsewhere,"journal.json"));
                Need(File.ReadAllText(journal)==record,"the link leads to a journal");
                Need(NativeInstaller.Unopened(left)==bare(left),"a file link with the journal's name");
                File.Delete(journal);
                Junction(journal,elsewhere);
                Need(NativeInstaller.Unopened(left)==bare(left),"a folder link with the journal's name");
                Directory.Delete(journal,false);
                File.Move(Path.Combine(elsewhere,"journal.json"),journal);
                Need(NativeInstaller.Unopened(left)==emptied,"the journal is back");
                // A file that uninstall does not read as a journal with the
                // delete choice: the text that names no chats and no settings.
                string[] others={"","{","[]","null","\"delete\"",
                    record.Replace("\"delete\"","\"keep\""),record.Replace("\"delete\"","\"Delete\""),
                    record.Replace("\"choice\": \"delete\"","\"choice\": 1"),
                    record.Replace("\"schema\": 1","\"schema\": 2"),record.Replace("\"schema\": 1","\"schema\": \"1\""),
                    record.Replace("\"schema\": 1","\"schema\": true"),record.Replace("\"schema\": 1","\"schema\": 1.5"),
                    record.Replace("\"schema\": 1, ",""),
                    record.Replace("0123456789abcdef0123456789abcdef","0123456789ABCDEF0123456789abcdef"),
                    record.Replace("0123456789abcdef0123456789abcdef","0123456789abcdef0123456789abcde"),
                    record.Replace("0123456789abcdef0123456789abcdef","0123456789abcdef0123456789abcdef0"),
                    record.Replace("0123456789abcdef0123456789abcdef","0123456789abcdef0123456789abcdef\\n"),
                    record.Replace(", \"token\": \"0123456789abcdef0123456789abcdef\"",""),
                    record+new string(' ',4097-record.Length)};
                for(int index=0;index<others.Length;index++) {
                    File.WriteAllText(journal,others[index]);
                    Need(!NativeInstaller.Emptied(left) && NativeInstaller.Unopened(left)==bare(left),"not a journal with the delete choice: file "+index);
                }
                // The largest file that is read, with a further field, as uninstall accepts it.
                string largest=record.Replace("{","{\"more\": \""+new string('x',4096-record.Length-12)+"\", ");
                File.WriteAllText(journal,largest);
                journalFacts=facts(journal);
                Need(new FileInfo(journal).Length==4096 && NativeInstaller.Unopened(left)==emptied,"a journal of 4096 bytes is read");
                Need(facts(journal)==journalFacts,"the look at a journal of 4096 bytes changes no creation time, no write time and no attribute of it");
                // Bytes that are not UTF-8 are no journal.
                File.WriteAllBytes(journal,new byte[]{0x7b,0xff,0x7d});
                Need(NativeInstaller.Unopened(left)==bare(left),"bytes that are not UTF-8");
                // A record that is whole, except for one byte in a text value
                // that is not UTF-8. A reader that put another character in the
                // place of that byte would take the record.
                byte[] broken=System.Text.Encoding.ASCII.GetBytes(record.Replace("{","{\"more\": \"X\", "));
                broken[Array.IndexOf(broken,(byte)'X')]=0xff;
                File.WriteAllBytes(journal,broken);
                Need(NativeInstaller.Unopened(left)==bare(left),"a record with one byte in a text value that is not UTF-8");
                // A folder with the journal's name is no journal.
                File.Delete(journal); Directory.CreateDirectory(journal);
                Need(NativeInstaller.Unopened(left)==bare(left),"a folder with the journal's name");
                Directory.Delete(journal); File.WriteAllText(journal,record);
                // The look shares the journal with every other access. A program
                // that has it open for writing does not stop the look, and while
                // the look's kind of handle is open, the file can be deleted (the
                // last step of a removal deletes it).
                using(new FileStream(journal,FileMode.Open,FileAccess.ReadWrite,FileShare.ReadWrite|FileShare.Delete))
                    Need(NativeInstaller.Unopened(left)==emptied,"a journal that another program has open for writing is read");
                using(new FileStream(journal,FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete)) {
                    File.Delete(journal);
                    // The name goes at once, also while that handle is open: the
                    // last step lists the folder directly after its deletion.
                    Need(!Directory.GetFileSystemEntries(left).Any(entry=>Path.GetFileName(entry)==NativeInstaller.Journal),
                        "the journal's name is gone while a handle of the look's kind is open");
                    Need(NativeInstaller.Unopened(left)==bare(left),"a journal that was deleted is no journal");
                }
                Need(!File.Exists(journal),"the journal could be deleted while a handle of the look's kind was open");
                File.WriteAllText(journal,record);
                // The case wrote this journal anew, and no look has reached it yet.
                journalFacts=facts(journal);
                // A journal that another program holds for itself is a doubt.
                using(new FileStream(journal,FileMode.Open,FileAccess.ReadWrite,FileShare.None))
                    Need(NativeInstaller.Unopened(left)==bare(left),"a journal that cannot be opened");
                Need(NativeInstaller.Unopened(left)==emptied,"the journal is read again");
                // The looks changed nothing in the folder.
                string[] names=Directory.GetFileSystemEntries(left).Select(entry=>Path.GetFileName(entry)).OrderBy(name=>name,StringComparer.Ordinal).ToArray();
                Need(String.Join("|",names)=="my notes.txt|unified-setup-complete.json|unified-uninstall-last|unified-uninstall.json",
                    "the folder holds what the case put there: "+String.Join("|",names));
                Need(File.ReadAllText(notes)=="mine" && File.ReadAllText(journal)==record &&
                    File.ReadAllText(Path.Combine(left,NativeInstaller.Complete))=="{}","the person's file and both records are unchanged");
                Need(facts(journal)==journalFacts && facts(Path.Combine(left,NativeInstaller.Complete))==completeFacts &&
                    facts(notes)==notesFacts,"a look changes no creation time, no write time and no attribute of the journal, of setup's record and of the person's file");
                Need(String.Join(",",NativeInstaller.Data)==String.Join(",",seven),"the looks leave setup's list of the seven names as it was");
                Need(NativeInstaller.RootState(left)=="installed","setup still takes the folder for a finished installation");

                // The two looks of a second setup run (Signs) and the texts that
                // they choose, in a folder of its own: these cases begin with no
                // entry of the journal's name.
                string seen=Make(work,"Seen");
                File.WriteAllText(Path.Combine(seen,NativeInstaller.Complete),"{}");
                string seenJournal=Path.Combine(seen,NativeInstaller.Journal), seenApp=Path.Combine(seen,"app");
                string whole="Amplifier is already installed in "+seen+", but setup cannot open it. "+
                    "Setup cannot find a program file that it needs to open Amplifier from that folder.\n\n"+
                    "Keep that folder. Amplifier keeps your chats and settings in it. This version of setup cannot repair it.";
                Need(NativeInstaller.Signs(seen)=="other" && NativeInstaller.Unopened(seen)==bare(seen),"no journal entry and no folder app");
                // No entry with the journal's name, and the folder app: the one
                // state in which a text says that Amplifier keeps the person's
                // chats and settings in the folder.
                Directory.CreateDirectory(seenApp);
                Need(NativeInstaller.Signs(seen)=="kept" && NativeInstaller.Unopened(seen)==whole,"no journal entry, and the folder app: the text that names chats and settings");
                File.WriteAllText(Path.Combine(seenApp,"unified.sqlite3"),"data");
                Need(NativeInstaller.Signs(seen)=="kept" && NativeInstaller.Unopened(seen)==whole,"the same with a file in the folder app: setup does not look into it");
                // An entry with the journal's name, whatever it is. Setup does not
                // open it: an empty file, a file that is no record, a file that
                // another program holds for itself, a folder, a link to a file,
                // a link whose file is gone, and a link to a folder.
                File.WriteAllText(seenJournal,"");
                string seenFacts=facts(seenJournal);
                Need(NativeInstaller.Signs(seen)=="removal" && NativeInstaller.Unopened(seen)==bare(seen),"an empty file with the journal's name");
                Need(facts(seenJournal)==seenFacts,"the look changes no creation time, no write time and no attribute of the entry with the journal's name");
                File.WriteAllText(seenJournal,"{");
                Need(NativeInstaller.Signs(seen)=="removal" && !NativeInstaller.Emptied(seen),"a file with the journal's name that is no record");
                using(new FileStream(seenJournal,FileMode.Open,FileAccess.ReadWrite,FileShare.None))
                    Need(NativeInstaller.Signs(seen)=="removal","a file with the journal's name that another program holds for itself");
                // A look that Windows refuses is a doubt: nothing about a removal,
                // and nothing about chats and settings, also with the folder app.
                Unreadable(seenJournal,true); Unlistable(seen,true);
                Need(Refused(()=>File.GetAttributes(seenJournal)),"Windows refuses the look at the entry with the journal's name");
                Need(NativeInstaller.Signs(seen)=="other" && NativeInstaller.Unopened(seen)==bare(seen),"a look that Windows refuses, with the folder app");
                Unlistable(seen,false); Unreadable(seenJournal,false);
                Need(NativeInstaller.Signs(seen)=="removal","Windows answers the look again");
                File.Delete(seenJournal); Directory.CreateDirectory(seenJournal);
                Need(NativeInstaller.Signs(seen)=="removal" && NativeInstaller.Unopened(seen)==bare(seen),"a folder with the journal's name");
                Directory.Delete(seenJournal);
                File.WriteAllText(Path.Combine(elsewhere,"record.json"),record);
                FileLink(seenJournal,Path.Combine(elsewhere,"record.json"));
                Need(NativeInstaller.Signs(seen)=="removal" && NativeInstaller.Unopened(seen)==bare(seen),"a file link with the journal's name");
                File.Delete(Path.Combine(elsewhere,"record.json"));
                Need(NativeInstaller.Signs(seen)=="removal","a link with the journal's name whose file is gone");
                File.Delete(seenJournal);
                Junction(seenJournal,elsewhere);
                Need(NativeInstaller.Signs(seen)=="removal","a folder link with the journal's name");
                Directory.Delete(seenJournal,false);
                Need(NativeInstaller.Signs(seen)=="kept","without an entry of the journal's name");
                // The entry app: only a folder that is no link counts.
                File.Delete(Path.Combine(seenApp,"unified.sqlite3")); Directory.Delete(seenApp);
                File.WriteAllText(seenApp,"a file");
                Need(NativeInstaller.Signs(seen)=="other" && NativeInstaller.Unopened(seen)==bare(seen),"a file with the name app");
                File.Delete(seenApp);
                Junction(seenApp,elsewhere);
                Need(NativeInstaller.Signs(seen)=="other" && NativeInstaller.Unopened(seen)==bare(seen),"a link with the name app");
                Directory.Delete(seenApp,false);
                // Windows gives a folder App for the path with app.
                Directory.CreateDirectory(Path.Combine(seen,"App"));
                Need(NativeInstaller.Signs(seen)=="kept","a folder under another spelling of the name app");
                Directory.Delete(Path.Combine(seen,"App"));
                // A folder that is not there: no look gets an answer.
                Need(NativeInstaller.Signs(Path.Combine(work,"no such folder"))=="other","a folder that is not there");
                // The question of a second run with no entry of the journal's name.
                string offered="Amplifier is already installed on this PC, but setup did not find it in the Start menu.\n\n"+
                    "Select Yes to add it to the Start menu again and start it now.";
                Need(NativeInstaller.Offer(false,true)==offered+" Your chats and settings are kept." && NativeInstaller.Offer(false,false)==offered,
                    "the question without a Start-menu entry names chats and settings only when the looks say so");
                string opening="Amplifier is already installed on this PC.\n\nSelect Yes to open it now.\n\n"+
                    "You can also open it from the Start menu: Amplifier.";
                Need(NativeInstaller.Offer(true,true)==opening && NativeInstaller.Offer(true,false)==opening,"the question with a Start-menu entry");
                string unadded="Setup could not add Amplifier to the Start menu. Setup tries to start Amplifier now.\n\n"+
                    "To open it later, run this setup file again.";
                Need(NativeInstaller.Unadded(true)==unadded+" Your chats and settings are kept." && NativeInstaller.Unadded(false)==unadded,
                    "the message after a failed entries step names chats and settings only when the looks say so");
                // The texts for a folder with an entry of the journal's name.
                string halted="Setup found an uninstall record in this folder:\n"+seen+"\n\n"+
                    "Amplifier does not open while that record is there. Setup did not start it.\n\n"+
                    "To finish that uninstall, select Uninstall Amplifier in the Start menu or in the Windows Apps list.";
                string asked="Setup found an uninstall record in this folder:\n"+seen+"\n\n"+
                    "Amplifier does not open while that record is there. Setup does not start it. "+
                    "Setup did not find Amplifier in the Start menu.\n\n"+
                    "Select Yes, and setup tries to add Amplifier to the Start menu again, so that you can finish that uninstall from there.";
                Need(NativeInstaller.Removing(seen,true)==halted && NativeInstaller.Removing(seen,false)==asked,"the two first texts of a folder with an uninstall record");
                string added="Setup added Amplifier to the Start menu. "+
                    "Setup did not start Amplifier, because it found an uninstall record in this folder:\n"+seen+"\n\n"+
                    "To finish that uninstall, select Uninstall Amplifier in the Start menu.";
                string restart="Setup could not add Amplifier to the Start menu. "+
                    "Setup did not start Amplifier, because it found an uninstall record in this folder:\n"+seen+"\n\n"+
                    "Restart Windows. Then run this setup file again.";
                // No journal of a delete: the entries could not be added, and the step is a restart.
                Need(!NativeInstaller.Emptied(seen) && NativeInstaller.Unstarted(seen,false)==restart && NativeInstaller.Unstarted(seen,true)==added,
                    "after the entries step, with no journal of a delete");
                // After the entries step, the journal of a delete and none of the
                // person's data: setup cannot finish that removal, and the step
                // is to move the folder.
                string moved="Setup could not add Amplifier to the Start menu. "+
                    "Setup did not start Amplifier, because it found an uninstall record in this folder:\n"+seen+"\n\n"+
                    "Setup found no chats or settings in the folder.\n\n"+
                    "If another Amplifier message is open, answer it first. "+
                    "If the folder is still there a few minutes later, move or rename it. Then run this setup file again.";
                File.WriteAllText(seenJournal,record);
                Need(NativeInstaller.Emptied(seen) && NativeInstaller.Unstarted(seen,false)==moved && NativeInstaller.Unstarted(seen,true)==added,
                    "after the entries step, with the journal of a delete and no data");
                // The same journal, and data: a restart.
                Directory.CreateDirectory(seenApp); File.WriteAllText(Path.Combine(seenApp,"unified.sqlite3"),"data");
                Need(!NativeInstaller.Emptied(seen) && NativeInstaller.Unstarted(seen,false)==restart,"after the entries step, with the journal of a delete and data");
                File.Delete(Path.Combine(seenApp,"unified.sqlite3")); Directory.Delete(seenApp);
                File.Delete(seenJournal);
                // These looks changed nothing in the folder.
                names=Directory.GetFileSystemEntries(seen).Select(entry=>Path.GetFileName(entry)).OrderBy(name=>name,StringComparer.Ordinal).ToArray();
                Need(String.Join("|",names)=="unified-setup-complete.json" && File.ReadAllText(Path.Combine(seen,NativeInstaller.Complete))=="{}",
                    "the second run's looks leave the folder and setup's record as they were: "+String.Join("|",names));

                // A folder above the target that other accounts can change is named.
                string open=Path.Combine(work,"open"); Directory.CreateDirectory(Path.Combine(open,"inner"));
                InstallStorage.Check(Path.Combine(open,"inner"));
                OpenToOthers(open);
                IOException above=null;
                try { InstallStorage.Check(Path.Combine(open,"inner")); } catch(IOException error) { above=error; }
                Need(above!=null && (string)above.Data["path"]==open,"the refused folder is named");
                string[] text=NativeInstaller.Explain(above,"Checking this PC",false);
                Need(text[0].Contains("other accounts") && text[0].Contains(open) && text[1].Contains("permissions"),"shared folder text");

                // Plain stops: a cause and a next step, never exception text.
                text=NativeInstaller.Explain(new SetupStop("cause","next"),"stage",false);
                Need(text[0]=="cause" && text[1]=="next","stop passes through");
                text=NativeInstaller.Explain(new WebException("secret text"),"Downloading Amplifier",false);
                Need(text[0].Contains("Downloading Amplifier") && text[1].Contains("internet") && !text[0].Contains("secret"),"network");
                text=NativeInstaller.Explain(new InvalidDataException("Artifact SHA-256 mismatch."),"Downloading Amplifier",false);
                Need(text[0].Contains("damaged"),"checksum");
                var busy=new System.ComponentModel.Win32Exception(32); busy.Data["path"]="C:\\Users\\name";
                text=NativeInstaller.Explain(busy,"Checking this PC",false);
                Need(text[0].Contains("Another program may be using it") && text[1].StartsWith("Restart Windows"),"folder in use");
                text=NativeInstaller.Explain(new InvalidDataException("Bootstrap child failed; private."),"Checking the installation",false);
                Need(text[0]=="Setup could not finish this step: Checking the installation." && text[1]=="Run setup again.","generic step");
                text=NativeInstaller.Explain(new InvalidDataException("x"),"Adding Amplifier to the Start menu",true);
                Need(text[0].StartsWith("Amplifier is installed") && text[1].Contains("select Yes to open"),"installed");

                // The sign-in task read: this runner has no Amplifier task.
                string started;
                task=NativeInstaller.SignInTask(out started);
                Need((task=="absent" || task=="unavailable") && started==null,"no sign-in task on this runner");

                // This runner is not an ordinary Windows 11 sign-in. The checks that
                // run before any question must stop with a plain cause and next step.
                SetupStop stop=null; string state=null;
                try { NativeInstaller.Precheck(out state); } catch(SetupStop error) { stop=error; }
                if(elevation!="none") {
                    Need(stop!=null && stop.Next.Length>20,"elevated sign-in stops plainly");
                    Need(elevation=="run-as-administrator" ? stop.Message.Contains("Run as administrator")
                        : elevation=="always-administrator" ? stop.Message.Contains("runs every program as administrator")
                        : stop.Message.Contains("administrator rights"),"elevation cause");
                }
                outcome=stop==null?"precheck passed: "+state:"precheck stopped";
                // Which check stopped it, from setup's own platform check and not
                // from a text: a standard account passes the elevation part, so
                // its platform stop is the Windows version or the processor.
                SetupStop platform=null;
                try { NativeInstaller.Platform(); } catch(SetupStop error) { platform=error; }
                reached=stop==null?"none":platform==null || stop.Message!=platform.Message?"after-platform"
                    :elevation!="none"?"elevation":"windows-or-processor";

                foreach(string bad in new[]{"","..","a\\b","Amplifier ","con:",new string('a',65)})
                    Need(Refused(()=>Make(work,bad)),"unsafe folder name");
                report["precheck"]=outcome; report["precheckStop"]=reached;
                report["signInTask"]=task; report["ordinaryFolder"]=plain;
                }
                report["ok"]=true; report["stage"]="complete";
            } catch(Exception error) {
                report["ok"]=false;
                Console.Error.WriteLine(error.Message);
            } finally {
                try { Clean(Long(work)); } catch(Exception) {}
                report["cleanup"]=!Directory.Exists(work);
                if(!(bool)report["cleanup"]) report["ok"]=false;
            }
            report["assertions"]=assertions;
            Console.WriteLine(new JavaScriptSerializer().Serialize(report));
            return (bool)report["ok"]?0:1;
        }
    }
}
