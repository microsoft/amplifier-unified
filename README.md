# Amplifier

Amplifier is an AI workspace for your ideas, projects, and everyday work. Chat or
talk with an assistant, hand off tasks, and follow progress using the AI accounts
you already have.

## [Get Amplifier →](https://microsoft.github.io/amplifier/)

Download the Amplifier app for [Mac](docs/INSTALL.md#mac),
[Windows 11](docs/INSTALL.md#windows), or [Ubuntu](docs/INSTALL.md#linux) from
the [Amplifier website](https://microsoft.github.io/amplifier/). Everything you
need is included—no Python, Git, or developer tools required.

For a server, WSL, or terminal-only machine, use the
[shell/headless installer](docs/INSTALL.md#script-installation) and open
Amplifier in your browser. See all [installation options](docs/INSTALL.md#downloads).

Already installed? Open **Settings → Updates & repair**. Upgrading from an older
setup? Run the current installer once—your existing chats and settings stay in
place.

## Start a conversation

1. Open **Amplifier** and sign in.
2. Connect an AI account when prompted.
3. Start a chat and describe what you want done.

Press **Enter** to send and **Shift+Enter** for a new line. You can attach files
or images directly in chat.

To return later, open **Amplifier** from your Mac Applications folder, Windows
Start menu, or Ubuntu app menu.

## Help and more options

- **Settings:** connect AI accounts, add tools, and manage updates.
- [Installation help](docs/INSTALL.md): platform setup notes and downloads.
- [Repair Amplifier](docs/RESET.md): fix a broken install while keeping your chats.
- [Use from another device](docs/DEPLOYMENT.md): connect over your network or Tailscale.

## Advanced installation and development

For manual installation and custom services, see the
[deployment guide](docs/DEPLOYMENT.md#manual-installation).

To work on Amplifier, see [Contributing](CONTRIBUTING.md).
Browser client source lives in
[amplifier-client-web](https://github.com/microsoft/amplifier-client-web).
For integrations, see the [architecture guide](docs/architecture/README.md)
and [ACP backend](docs/architecture/unified-acp-backend.md).

<!-- ecosystem-map:start -->
## Where this fits

A complete AI workspace with its own web host, selected browser client, and configurable Amplifier execution.

Roles: Experience, Conversation. Supports: Agent Instance, Tool, Connection.

![Ecosystem roles and component relationships](docs/ecosystem-map.svg)

[Product website](https://microsoft.github.io/amplifier/) · [Ecosystem map](https://microsoft.github.io/amplifier-constellation/projects/amplifier-unified/) · [Open the map](docs/ecosystem-map.svg) · [Map guide](https://github.com/microsoft/amplifier-constellation/blob/main/docs/ecosystem-maps.md)

<details>
<summary>The five shared building blocks</summary>

[![Experience, Conversation, Agent Instance, Connection and Tool](https://raw.githubusercontent.com/microsoft/amplifier-constellation/main/site/assets/art/building-blocks.png)](https://microsoft.github.io/amplifier-constellation/)

</details>

<!-- ecosystem-map:end -->

## Contributing

> [!NOTE]
> This project is not currently accepting external contributions, but we're actively working toward opening this up. We value community input and look forward to collaborating in the future. For now, feel free to fork and experiment!

Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
