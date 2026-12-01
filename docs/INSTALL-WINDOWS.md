# Windows installation details

The Windows installer is available in the [download table](INSTALL.md#downloads).
Setup can preserve a recognized earlier installation and its original data folders.
The folder observations below describe fresh installations.

If your organization blocks a download or certificate, ask IT for help. These
steps do not override the policies on a managed computer.

This is a preview. The setup file is not signed yet, so your browser asks you to
confirm the download. You do not need WSL, Python, Git or a terminal. The steps
below describe Microsoft Edge.

1. Download the setup file from the Windows row of the
   [download table](INSTALL.md#downloads).
2. Microsoft Edge holds the download and says that the file "isn't commonly
   downloaded". In the Downloads list, point at the file and select
   **More actions (…)**, then **Keep**. Edge then shows "Publisher: Unknown".
   Select the small arrow next to **Delete**, then **Keep anyway**.
3. Open the file: select **Open file** in the Downloads list, or double-click
   the file in your Downloads folder. Do not use "Run as administrator". Select
   **OK** to install. If Setup recognizes an earlier installation, its offer
   explains that it will keep your chats, settings and accounts. Let active work
   finish before confirming; Setup stops the existing service normally.
   When installation finishes, choose **Yes** to start Amplifier, or **No** to
   leave it stopped and open it later from the Start menu.
4. The first start can take a few minutes. Amplifier shows one
   message; select **OK**. Windows then shows a "Security Warning" that asks
   whether to install a certificate named "Amplifier Unified (this PC only)".
   Select **Yes**. Windows preselects **No**, so do not only press Enter.
   Amplifier uses this certificate only for the connection between your browser
   and Amplifier on this PC. Amplifier then opens in your browser.
5. Connect an AI account in the app. If Microsoft Edge offers to save your key
   as a password, select **Not now**.

Your first message takes longer than later ones (about a minute in our test).
Amplifier shows "Preparing chat…" during that time.

To open Amplifier later, use the Start menu: **Amplifier Unified**.

## Repair an update that times out

Use full Windows Setup when an update fails or Amplifier cannot start. Setup
runs independently of the installed updater and keeps your data. The newest
repair-capable installer can reinstall the same exact release or install a newer
one. It can replace damaged program files without running them first.
The installation's identity records must still be intact; Setup preserves an
unrecognized installation rather than guessing which files belong to it.

Check the [download table](INSTALL.md#downloads) and
[repair availability](RESET.md) before choosing the installer. The 0.138.10
preview fixes an older verification timeout, but does not include general
same-version repair. You do not need to uninstall Amplifier or delete any data:

1. Let running work finish. Open the repair Setup file under the same Windows
   account. Do not use **Run as administrator**.
2. Choose **Yes** when Setup asks **“Update or repair Amplifier and keep your
   chats and settings?”** Setup stops Amplifier normally before replacing its
   program files. Your chats, settings and saved accounts stay in place.
3. Wait for Setup to finish. Starting Amplifier is a separate choice: select
   **Yes** at **“Start Amplifier now?”**, or **No** to leave it stopped and open
   **Amplifier Unified** from the Start menu later.

Keep that same Setup file. If the operation is interrupted, reopen it and follow
its recovery or temporary-file cleanup prompt. Recovery checks the saved result
without starting another update. Amplifier stays stopped until you choose to
start it. If Setup asks you to run it again to finish updating, follow that message.

This repair does not change your organization's download or certificate policies.
Blocked component downloads are a separate issue; see
[Network access](INSTALL.md#network-access) and share the blocked address with IT.

## Other setup messages

In these cases, setup or the first start does not finish. A message says what
to do:

- Setup says: "This Windows sign-in runs every program as administrator."
  Sign in to Windows with a standard account, or turn User Account Control
  on, and then run setup again.
- Setup says that the path of the Amplifier folder "is too long for Windows"
  (the limit is 59 characters). Use a Windows account with a shorter name.
- In step 4, Amplifier says that "this PC's security settings do not let it
  finish setting up its private connection to your browser". If your
  organization manages this PC, ask its IT support to trust the certificate
  file named in the message for your account.

## Preview limits

- **PC:** Windows 11 with an Intel or AMD processor. ARM processors are not
  supported yet.
- **Account:** Amplifier installs for your own Windows account only. It does not
  need administrator rights.
- **Folder:** Amplifier installs into `%LOCALAPPDATA%\Amplifier` and keeps your
  chats, settings and accounts there. What a chat writes outside that folder
  depends on the AI connection:
  - **OpenAI API:** after a chat in our tests on a PC, we looked for a file
    or folder with "amplifier" in its name. We looked directly in the usual
    places of the Windows account, such as the profile folder, AppData,
    Documents and the Desktop. Outside the folder, we found only one that
    Amplifier made: the Start-menu entry from setup. We did not look inside
    other folders there or on the rest of the disk.
  - **Anthropic API:** up to version 0.106.2, a chat writes one small file
    outside the folder: `%USERPROFILE%\.amplifier\rate-limit-state.json`. We
    saw this in a test on a PC. From version 0.106.3 on, Amplifier writes
    that file inside the folder instead. We tested a new installation of
    version 0.106.3 on a PC with one chat and one "Send test message" check
    of the connection. Both wrote the file inside the folder. The folder
    `%USERPROFILE%\.amplifier` did not appear. A file that an earlier
    version wrote stays where it is. Later versions do not use it, and
    uninstall does not remove it. You can delete it.
  - **GitHub Copilot Subscription:** its component makes two folders,
    `%USERPROFILE%\.amplifier-provider-github-copilot` and
    `%LOCALAPPDATA%\amplifier-provider-github-copilot`. We read this in its
    source code. We have not tested it on a PC.
  - **ChatGPT Subscription**, **Google Gemini API** and
    **OpenAI Compatible API:** we have not tested this.
- **Uninstall:** open **Settings > Apps > Installed apps**, find
  **Amplifier Unified (unsigned preview)**, select **More options (…)**, then
  **Uninstall**, then **Uninstall** again. Amplifier first asks: "Do you also
  want to delete your chats, settings and saved accounts?"
  - **No** uninstalls Amplifier and keeps the folder. Your chats, settings and
    accounts stay there, together with the program files (1.4 GB to 1.9 GB in
    our tests).
  - **Yes** leads to a second question: "Delete everything that Amplifier keeps
    in this folder?" **Yes** there uninstalls Amplifier and deletes your chats,
    settings, saved accounts and stored keys, the files that Amplifier or you
    saved in its workspace folder, and the program files. This cannot be
    undone. **No** there changes nothing.
  - **Cancel** changes nothing. Amplifier stays installed.

  These are the results of an uninstall that finishes. If Amplifier finds that
  it is working on a chat, it asks before it stops that work. An uninstall
  stops Amplifier and removes it from the Start menu and the Apps list. If
  Windows asks whether to delete a certificate, select **Yes** each time.

  After a delete, Amplifier says "Amplifier is uninstalled." When you close
  that message, it starts to remove its last program files and then the
  folder. A file or folder directly in the Amplifier folder whose name
  Amplifier does not use stays, and then the folder stays too. If that last
  step does not finish, the folder stays, and some program files can stay in
  it.

  An uninstall can stop before its end. If Amplifier then shows a message,
  the message says what happened and what to do next. If it says that
  Amplifier "could not begin to delete its folder", that uninstall deleted
  nothing in the folder. If it says that Amplifier "could not finish its
  removal from this PC", or that some of your chats, settings or saved
  accounts "could not be deleted", a part of the folder can already be
  deleted: do not open Amplifier, and uninstall again. At that next uninstall,
  the first question can be another one: "The removal of Amplifier from this
  PC did not finish." **Yes** there leads to the second question above, and
  **No** changes nothing.

  Amplifier can also ask only "Uninstall Amplifier?" with **Yes** and **No**,
  for example in an installation from an earlier setup file. There, **Yes**
  uninstalls and leaves the folder, and **No** changes nothing.

The [native Windows design and status](design/native-windows-installation.md)
records what is tested.
