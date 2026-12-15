; makensis /DVERSION=1.3.0 setup.nsi      (after pyinstaller den.spec)
; Each version gets its own folder. The service moves to the new one only once it has been seen to work,
; so a bad update leaves the old version running.
Unicode true
!include LogicLib.nsh
!define APP "SmartFox Den"
!define KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\SmartFoxDen"
Name "${APP}"
OutFile "SmartFox-Den-Setup-${VERSION}.exe"
Icon "icon.ico"
UninstallIcon "icon.ico"
RequestExecutionLevel admin
SetCompressor /SOLID lzma
BrandingText "SmartFox Solutions, Decatur, Alabama"
VIProductVersion "${VERSION}.0"
VIAddVersionKey ProductName "${APP}"
VIAddVersionKey CompanyName "SmartFox Solutions"
VIAddVersionKey FileDescription "${APP} Setup"
VIAddVersionKey FileVersion "${VERSION}"
VIAddVersionKey LegalCopyright "SmartFox Solutions"
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Function .onInit
  SetRegView 64
  StrCpy $INSTDIR "$PROGRAMFILES64\SmartFox Den"
FunctionEnd

Function un.onInit
  SetRegView 64
  StrCpy $INSTDIR "$PROGRAMFILES64\SmartFox Den"
FunctionEnd

Section
  SetShellVarContext all
  ; Started by a person: close running copies, also ones from before there was a setup program.
  ; Started by the service for an update: leave people's tray icons alone, they switch over by themselves.
  ${IfNot} ${Silent}
  ${OrIf} ${FileExists} "$INSTDIR\${VERSION}\SmartFox Den.exe"
    nsExec::Exec '"$SYSDIR\sc.exe" stop SmartFoxDen'
    Sleep 4000
    nsExec::Exec '"$SYSDIR\taskkill.exe" /F /IM "SmartFox Den.exe"'
    nsExec::Exec '"$SYSDIR\taskkill.exe" /F /IM "back-it-UP.exe"'
    Sleep 1000
  ${EndIf}
  SetOutPath "$INSTDIR\${VERSION}"
  File /r "dist\SmartFox Den\*.*"
  FileOpen $1 "$INSTDIR\installed.txt" w
  FileWrite $1 "This folder belongs to SmartFox Den."
  FileClose $1
  SetOutPath "$INSTDIR"

  DetailPrint "Starting the backup service..."
  ExecWait '"$INSTDIR\${VERSION}\SmartFox Den.exe" check' $0
  ${If} $0 == 0
    ExecWait '"$INSTDIR\${VERSION}\SmartFox Den.exe" install' $0
  ${EndIf}
  ${If} $0 != 0
    RMDir /r "$INSTDIR\${VERSION}"
    SetErrorLevel 2
    MessageBox MB_ICONSTOP "SmartFox Den ${VERSION} could not start, so it was not installed. Any earlier version is still in place.$\n$\nNeed help? Call 256-301-9993." /SD IDOK
    Abort
  ${EndIf}

  WriteUninstaller "$INSTDIR\uninstall.exe"
  CreateShortCut "$SMPROGRAMS\SmartFox Den.lnk" "$INSTDIR\${VERSION}\SmartFox Den.exe"
  WriteRegStr HKLM "${KEY}" "DisplayName" "${APP}"
  WriteRegStr HKLM "${KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKLM "${KEY}" "Publisher" "SmartFox Solutions"
  WriteRegStr HKLM "${KEY}" "DisplayIcon" "$INSTDIR\${VERSION}\SmartFox Den.exe"
  WriteRegStr HKLM "${KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKLM "${KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKLM "${KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${KEY}" "NoRepair" 1
  ${IfNot} ${Silent}
    Exec '"$WINDIR\explorer.exe" "$INSTDIR\${VERSION}\SmartFox Den.exe"' ; through Explorer, so it opens as the person and not as administrator
  ${EndIf}
SectionEnd

Section Uninstall
  SetShellVarContext all
  ReadRegStr $1 HKLM "${KEY}" "DisplayIcon"
  ExecWait '"$1" uninstall' $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /IM "SmartFox Den.exe"'
  Sleep 1500
  Delete "$SMPROGRAMS\SmartFox Den.lnk"
  DeleteRegKey HKLM "${KEY}"
  SetOutPath "$TEMP"
  RMDir /r /REBOOTOK "$INSTDIR"
  ; Backups, and the settings in ProgramData\SmartFox Den, are left alone on purpose.
SectionEnd
