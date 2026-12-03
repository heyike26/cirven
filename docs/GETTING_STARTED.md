# Getting started

## Run Cirven on Windows

1. Download the Windows x64 ZIP and `SHA256SUMS.txt` from [Releases](https://github.com/heyike26/cirven/releases).
2. Compare the ZIP's SHA-256 against the matching line in the checksum file.
3. Extract the entire archive into a writable folder on D: or E:. Keep the extracted directory structure intact and use a separate folder for each installed version.
4. Double-click `START_EEAS.cmd`. Cirven verifies its installed files and starts a local service. This can take several minutes on a slow or busy drive.
5. Open model settings in Cirven to configure the connection you want to use.

To compute the checksum in PowerShell, run the following with your downloaded filename.

```powershell
Get-FileHash -Algorithm SHA256 .\Cirven-Windows-x64-037573c7573b.zip
```

## Keep your work

The app stores private state in the installation's `user-data` directory. Use `MAINTAIN_CIRVEN.cmd` to create or check a private backup. For recovery, use the same Windows account and a separate installation of the target program version. Keep snapshots private because they can contain local records and account data.

## Pair VS Code

The optional companion comes as a `.vsix` asset on the release page. Install it in VS Code, start the desktop app, and approve the pairing prompt in Cirven. The companion uses the desktop app's local connection. [Companion guide](../plugins/vscode-companion/README.en.md)

## Check an engineering delivery

Export the archive and its receipt from the workflow. The source checkout includes `scripts/verify_workflow_delivery.py`, which checks the file inventory and declared nested archives against the receipt. [Workflow verification](WORKFLOW_VERIFICATION.md)
