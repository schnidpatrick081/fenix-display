; A320 Display setup. Language is chosen on the first page and applied to the whole wizard.
#define AppExe "Fenix Display.exe"
#define Payload "C:\Users\schmi\Desktop\a320\tools"
#define DesktopExe "C:\Users\schmi\AppData\Local\MyOwnA320\Fenix Display.exe"

[Setup]
AppId={{8F3C1A20-7B44-4E1D-9C55-A320D15A0001}
AppName=A320 Display
AppVersion=0.2.26
VersionInfoVersion=0.2.26.0
AppPublisher=A320 Display
VersionInfoProductName=A320 Display
VersionInfoDescription=A320 Display Setup
DefaultDirName={localappdata}\MyOwnA320
DefaultGroupName=A320 Display
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=output
OutputBaseFilename=A320-Display-Setup
SetupIconFile=scheibe.ico
UninstallDisplayIcon={app}\scheibe.ico
WizardStyle=modern
WizardImageFile=wizard-side.png
WizardSmallImageFile=wizard-small.png
WizardImageStretch=yes
Compression=lzma2
SolidCompression=yes
MinVersion=10.0
DisableWelcomePage=no
ShowLanguageDialog=no
UsePreviousLanguage=no
LanguageDetectionMethod=uilanguage
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "de"; MessagesFile: "compiler:Languages\German.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Messages]
de.WelcomeLabel1=A320 Display einrichten
de.WelcomeLabel2=Die Verknüpfung auf dem Desktop heißt A320 Display.%n%nDie Main startet die Displays und den Server auf Port 8765. Auf dem Simulator-Rechner einmal Port 8765 freigeben und die Windows-Frage mit Ja bestätigen. Weitere Rechner tragen die Adresse des Simulator-Rechners ein. Die Fensterlage auf diesem PC bleibt erhalten.
en.WelcomeLabel1=Set up A320 Display
en.WelcomeLabel2=The desktop shortcut is named A320 Display.%n%nThe main window starts the displays and the server on port 8765. On the simulator computer, open port 8765 once and confirm the Windows prompt. Other computers enter the simulator computer's address. Window positions on this PC stay in place.
de.FinishedHeadingLabel=A320 Display ist eingerichtet
de.FinishedLabel=A320 Display starten. Die Main öffnet den Server auf Port 8765. Auf dem Simulator-Rechner einmal Port 8765 freigeben und mit Ja bestätigen. Grün heißt, der Server antwortet.
en.FinishedHeadingLabel=A320 Display is ready
en.FinishedLabel=Start A320 Display. The main window opens the server on port 8765. On the simulator computer, open port 8765 once and confirm with Yes. Green means the server answers.
de.ReadyLabel1=Das Setup richtet A320 Display ein. Die Main startet die Displays und den Server auf Port 8765.
en.ReadyLabel1=Setup will install A320 Display. The main window starts the displays and the server on port 8765.
de.ReadyLabel2a=Klicken Sie auf Installieren, um fortzufahren, oder auf Zurück, um die Angaben zu prüfen.
en.ReadyLabel2a=Click Install to continue, or Back to review the settings.
de.ClickNext=Weiter, um fortzufahren, oder Abbrechen, um das Setup zu schliessen.
en.ClickNext=Click Next to continue, or Cancel to exit Setup.

[CustomMessages]
de.PickLang=Sprache
en.PickLang=Language
de.OpenPort=Port 8765 freigeben (Windows fragt einmal nach)
en.OpenPort=Allow port 8765 (Windows asks once)
de.PortGroup=Netzwerk
en.PortGroup=Network

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce
Name: "openport"; Description: "{cm:OpenPort}"; GroupDescription: "{cm:PortGroup}"; Flags: checkedonce

[Files]
Source: "{#DesktopExe}"; DestDir: "{app}"; DestName: "{#AppExe}"; Flags: ignoreversion
Source: "scheibe.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Payload}\*"; DestDir: "{app}\package\tools"; Flags: recursesubdirs createallsubdirs ignoreversion; Excludes: "__pycache__\*,*.pyc,*.pyo,ui-lang.txt,layout.json,dcdu_logon.json,display_launcher_layout.json,traffic_network.json,*.log,edge_profiles\*,installer\*"

[Icons]
Name: "{autodesktop}\A320 Display"; Filename: "{app}\{#AppExe}"; IconFilename: "{app}\scheibe.ico"; Tasks: desktopicon
Name: "{autoprograms}\A320 Display"; Filename: "{app}\{#AppExe}"; IconFilename: "{app}\scheibe.ico"

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,A320 Display}"; Flags: nowait postinstall skipifsilent unchecked

[Code]
var
  LangCombo: TNewComboBox;
  LangLabel: TNewStaticText;
  Chosen: String;

function IsEn: Boolean;
begin
  Result := CompareText(Chosen, 'en') = 0;
end;

procedure ApplyLang;
begin
  if IsEn then
  begin
    WizardForm.Caption := 'A320 Display Setup';
    LangLabel.Caption := 'Language';
    WizardForm.WelcomeLabel1.Caption := 'Set up A320 Display';
    WizardForm.WelcomeLabel2.Caption :=
      'The desktop shortcut is named A320 Display.' + #13#10 + #13#10 +
      'The main window starts in English. It starts the displays and the server on port 8765. Setup asks Windows once to allow that port. Other computers enter this PC''s address and use the same port. Window positions on this PC stay in place.';
    WizardForm.BackButton.Caption := 'Back';
    WizardForm.CancelButton.Caption := 'Cancel';
  end
  else
  begin
    WizardForm.Caption := 'A320 Display Setup';
    LangLabel.Caption := 'Sprache';
    WizardForm.WelcomeLabel1.Caption := 'A320 Display einrichten';
    WizardForm.WelcomeLabel2.Caption :=
      'Die Verknüpfung auf dem Desktop heißt A320 Display.' + #13#10 + #13#10 +
      'Die Main startet auf Deutsch. Sie startet die Displays und den Server auf Port 8765. Das Setup fragt Windows einmal, ob dieser Port frei sein darf. Weitere Rechner tragen die Adresse dieses PCs ein und nutzen denselben Port. Die Fensterlage auf diesem PC bleibt erhalten.';
    WizardForm.BackButton.Caption := 'Zurück';
    WizardForm.CancelButton.Caption := 'Abbrechen';
  end;

  case WizardForm.CurPageID of
    wpReady:
      if IsEn then WizardForm.NextButton.Caption := 'Install'
      else WizardForm.NextButton.Caption := 'Installieren';
    wpFinished:
      if IsEn then WizardForm.NextButton.Caption := 'Finish'
      else WizardForm.NextButton.Caption := 'Fertigstellen';
  else
    if IsEn then WizardForm.NextButton.Caption := 'Next'
    else WizardForm.NextButton.Caption := 'Weiter';
  end;

  if WizardForm.CurPageID = wpSelectTasks then
  begin
    if IsEn then
    begin
      WizardForm.PageNameLabel.Caption := 'Additional tasks';
      WizardForm.PageDescriptionLabel.Caption := 'Which additional tasks should be performed?';
      if WizardForm.TasksList.Items.Count > 0 then
        WizardForm.TasksList.ItemCaption[0] := 'Desktop shortcut';
      if WizardForm.TasksList.Items.Count > 1 then
        WizardForm.TasksList.ItemCaption[1] := 'Allow port 8765 (Windows asks once)';
    end
    else
    begin
      WizardForm.PageNameLabel.Caption := 'Zusätzliche Aufgaben';
      WizardForm.PageDescriptionLabel.Caption := 'Welche zusätzlichen Aufgaben sollen ausgeführt werden?';
      if WizardForm.TasksList.Items.Count > 0 then
        WizardForm.TasksList.ItemCaption[0] := 'Verknüpfung auf dem Desktop';
      if WizardForm.TasksList.Items.Count > 1 then
        WizardForm.TasksList.ItemCaption[1] := 'Port 8765 freigeben (Windows fragt einmal nach)';
    end;
  end;

  if WizardForm.CurPageID = wpReady then
  begin
    if IsEn then
    begin
      WizardForm.PageNameLabel.Caption := 'Ready to install';
      WizardForm.PageDescriptionLabel.Caption := 'Setup is ready to install A320 Display.';
      WizardForm.ReadyMemo.Lines.Text :=
        'A320 Display will be installed.' + #13#10 +
        'The main window starts in English.' + #13#10 +
        'No saved displays, no DCDU and no server address from another computer are included.' + #13#10 +
        'Port 8765 is the same on every PC. Windows asks once during setup.';
    end
    else
    begin
      WizardForm.PageNameLabel.Caption := 'Bereit zur Installation';
      WizardForm.PageDescriptionLabel.Caption := 'Das Setup ist bereit, A320 Display zu installieren.';
      WizardForm.ReadyMemo.Lines.Text :=
        'A320 Display wird installiert.' + #13#10 +
        'Die Main startet auf Deutsch.' + #13#10 +
        'Keine gespeicherten Displays, kein DCDU und keine Server-Adresse von einem anderen Computer sind enthalten.' + #13#10 +
        'Port 8765 ist auf jedem PC derselbe. Windows fragt einmal während des Setups.';
    end;
  end;

  if WizardForm.CurPageID = wpFinished then
  begin
    if IsEn then
    begin
      WizardForm.FinishedHeadingLabel.Caption := 'A320 Display is ready';
      WizardForm.FinishedLabel.Caption :=
        'Start A320 Display. The main window opens in English and starts the server on port 8765. The port was requested during setup. Green means the server answers.';
      if WizardForm.RunList.Items.Count > 0 then
        WizardForm.RunList.ItemCaption[0] := 'Start A320 Display';
    end
    else
    begin
      WizardForm.FinishedHeadingLabel.Caption := 'A320 Display ist eingerichtet';
      WizardForm.FinishedLabel.Caption :=
        'A320 Display starten. Die Main öffnet auf Deutsch den Server auf Port 8765. Der Port wurde im Setup angefragt. Grün heißt, der Server antwortet.';
      if WizardForm.RunList.Items.Count > 0 then
        WizardForm.RunList.ItemCaption[0] := 'A320 Display starten';
    end;
  end;
end;

procedure LangChanged(Sender: TObject);
begin
  if LangCombo.ItemIndex = 1 then
    Chosen := 'en'
  else
    Chosen := 'de';
  ApplyLang;
end;

procedure InitializeWizard;
begin
  if ActiveLanguage = 'en' then
    Chosen := 'en'
  else
    Chosen := 'de';

  LangLabel := TNewStaticText.Create(WizardForm);
  LangLabel.Parent := WizardForm.WelcomePage;
  LangLabel.Caption := CustomMessage('PickLang');
  LangLabel.Left := WizardForm.WelcomeLabel2.Left;
  LangLabel.Top := WizardForm.WelcomeLabel2.Top + WizardForm.WelcomeLabel2.Height + ScaleY(18);

  LangCombo := TNewComboBox.Create(WizardForm);
  LangCombo.Parent := WizardForm.WelcomePage;
  LangCombo.Style := csDropDownList;
  LangCombo.Left := LangLabel.Left;
  LangCombo.Top := LangLabel.Top + LangLabel.Height + ScaleY(8);
  LangCombo.Width := ScaleX(220);
  LangCombo.Items.Add('Deutsch');
  LangCombo.Items.Add('English');
  if IsEn then
    LangCombo.ItemIndex := 1
  else
    LangCombo.ItemIndex := 0;
  LangCombo.OnChange := @LangChanged;
  ApplyLang;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  ApplyLang;
end;

procedure OpenPort8765;
var
  Code: Integer;
  Params: String;
begin
  if not WizardIsTaskSelected('openport') then
    Exit;
  Params :=
    '/c netsh advfirewall firewall delete rule name="MyOwnA320 Preview 8765" & ' +
    'netsh advfirewall firewall delete rule name="A320 Display 8765" & ' +
    'netsh advfirewall firewall add rule name="A320 Display 8765" dir=in action=allow protocol=TCP localport=8765 profile=private,domain';
  ShellExec('runas', ExpandConstant('{cmd}'), Params, '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Stamp: String;
begin
  if CurStep = ssPostInstall then
  begin
    Stamp := GetDateTimeString('yyyymmddhhnnss', #0, #0);
    SaveStringToFile(ExpandConstant('{app}\package\tools\launcher\ui-lang.txt'), Chosen + #13#10 + Stamp, False);
    OpenPort8765;
  end;
end;
