"""Static checks for the optional MetaTrader 5 ML component in the installer."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / "windows_vm/installers/install_mt_from_storagebox.ps1").read_text()
FUNC = re.search(r"(?ms)^function Install-MtMlComponent \{.*?^\}\n", TEXT).group(0)
CODE = re.sub(r"(?s)<#.*?#>", "", FUNC)


def test_component_is_a_separate_zip_on_the_same_share():
    assert "$MlZipUnc = Join-Path -Path $UncRoot -ChildPath 'MetaTrader5-ML.zip'" in TEXT
    assert "$MlRoot   = Join-Path -Path $env:ProgramData -ChildPath 'MetaQuotes\\ML'" in TEXT
    assert re.search(r"\$MlRequiredFiles = @\('[^)]+'\)", TEXT)


def test_only_called_once_and_only_for_mt5():
    calls = re.findall(r"(?m)^\s+Install-MtMlComponent .*$", TEXT)
    assert len(calls) == 1
    assert re.search(
        r"if \(\$MetaTraderVersion -eq 5\) \{\n\s+Install-MtMlComponent "
        r"-ZipPath \$MlZipUnc -Destination \$MlRoot\n\s+\}",
        TEXT,
    )


def test_runs_while_the_share_is_mapped_and_after_the_terminals_exist():
    call = TEXT.index("    Install-MtMlComponent -ZipPath")
    assert TEXT.index("    Connect-StorageBoxUnc -RemotePath") < call
    assert TEXT.index("    Install-MtLaunchHook -InstallRoot") < call
    assert call < TEXT.rindex("Remove-SmbMapping -RemotePath $UncRoot")


def test_a_failure_never_breaks_the_install():
    # Everything that can fail sits inside one try whose catch only warns.
    body = CODE.split("$stage = $null\n", 1)[1]
    assert body.lstrip().startswith("try {")
    catch = CODE.split("} catch {", 1)[1].split("} finally {", 1)[0]
    assert "Write-Warning" in catch and "throw" not in catch
    assert "exit" not in CODE.lower()


def test_existing_folder_is_left_alone_and_install_is_all_or_nothing():
    exists = CODE.index("if (Test-Path -LiteralPath $Destination)")
    assert exists < CODE.index("ExtractToDirectory($ZipPath, $stage)")
    assert CODE.index("foreach ($name in $MlRequiredFiles)") < CODE.index("::Move($stage, $Destination)")
    # Only our own staging folder is ever deleted.
    assert re.findall(r"Remove-Item -LiteralPath (\S+)", CODE) == ["$stage"]


def test_damaged_binaries_are_rejected_before_the_move():
    # .NET Framework's ZipFile does not verify CRCs (measured in PowerShell 5.1).
    check = CODE.index("Get-AuthenticodeSignature")
    assert CODE.index("ExtractToDirectory") < check < CODE.index("::Move($stage, $Destination)")
    assert "@('HashMismatch', 'NotSigned')" in CODE
