; Run one of the PowerShell hooks below and leave its exit code and output on
; the stack. The script's text goes to -Command, never to -File: an execution
; policy, including one a company sets by Group Policy (AllSigned, Restricted),
; only governs script files, and -ExecutionPolicy Bypass cannot override a
; Group Policy. The two paths travel in environment variables, so a user name
; with a quote in it cannot break the command. Every hook takes -InstallRoot.
!macro openProgramHook SCRIPT ARGUMENTS
  InitPluginsDir
  File /oname=$PLUGINSDIR\${SCRIPT} "${BUILD_RESOURCES_DIR}\${SCRIPT}"
  System::Call 'Kernel32::SetEnvironmentVariable(t, t)i ("OPENPROGRAM_HOOK", "$PLUGINSDIR\${SCRIPT}").r0'
  System::Call 'Kernel32::SetEnvironmentVariable(t, t)i ("OPENPROGRAM_INSTALL_ROOT", "$INSTDIR").r0'
  nsExec::ExecToStack `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "& ([scriptblock]::Create([IO.File]::ReadAllText($$env:OPENPROGRAM_HOOK))) -InstallRoot $$env:OPENPROGRAM_INSTALL_ROOT ${ARGUMENTS}"`
!macroend

; Stop background processes that run from an existing install before
; electron-builder launches its uninstaller. `customInit` runs after
; initMultiUser has restored the existing InstallLocation, so $INSTDIR is
; authoritative for both default and user-selected installation directories.
; A fresh install has nothing to stop and runs no PowerShell at all; the two
; files checked are the ones prepare-upgrade.ps1 takes as proof of an install.
;
; The visible Electron process remains handled by electron-builder's default
; CHECK_APP_RUNNING implementation. This hook only owns processes that run from
; the installation root. A thin install runs its worker from the version store
; in the user's state directory, which an upgrade of the shell does not touch.
!macro customInit
  ${If} ${FileExists} "$INSTDIR\OpenProgram.exe"
  ${AndIf} ${FileExists} "$INSTDIR\resources\app.asar"
    DetailPrint "Stopping OpenProgram background processes..."
    !insertmacro openProgramHook prepare-upgrade.ps1 ""
    Pop $0
    Pop $1
    ${If} $0 != 0
      DetailPrint "Unable to stop OpenProgram background processes: $1"
      MessageBox MB_OK|MB_ICONSTOP "OpenProgram could not stop its background worker. Close OpenProgram and try the installer again." /SD IDOK
      SetErrorLevel 12
      Quit
    ${EndIf}
  ${EndIf}
!macroend

; "Open with OpenProgram" in the user's Explorer menu, for a file, a folder, a
; folder's background and a drive. The App reads the path from --open-path=
; (main/windows/open-path.js). Explorer runs a command once per selected item,
; so the entry is offered for one item only. Windows 11 lists it under "Show
; more options": its short menu takes entries from signed packages alone.
; The App looks at the entries at each start (main/windows/explorer-menu.js):
; it writes them after an update that did not run this installer, puts them in
; its own language, and removes them where the user switched them off.
!macro openProgramMenuEntry KEY PATH
  ${if} $LANGUAGE == 2052
  ${orif} $LANGUAGE == 1028
    ; "Open with OpenProgram" in Chinese. As code points: makensis may read a
    ; file without a byte order mark in the build computer's code page.
    WriteRegStr HKCU "${KEY}" "" "${U+7528} OpenProgram ${U+6253}${U+5F00}"
  ${else}
    WriteRegStr HKCU "${KEY}" "" "Open with OpenProgram"
  ${endif}
  WriteRegStr HKCU "${KEY}" "Icon" "$INSTDIR\OpenProgram.exe"
  WriteRegStr HKCU "${KEY}" "MultiSelectModel" "Single"
  WriteRegStr HKCU "${KEY}\command" "" '"$INSTDIR\OpenProgram.exe" "--open-path=${PATH}"'
!macroend

; Leave in $1 the start of a command of the user's registry, as long as this
; folder's path, without the quote it may begin with.
!macro openProgramCommandFolder KEY VALUE
  ReadRegStr $0 HKCU "${KEY}" "${VALUE}"
  StrCpy $1 $0 1
  StrCmp $1 '"' 0 +2
  StrCpy $0 $0 "" 1
  StrLen $1 "$INSTDIR\"
  StrCpy $1 $0 $1
!macroend

; Take the menu entry away when it starts the App of this folder; another
; install may have replaced it.
!macro openProgramForgetMenuEntry KEY
  !insertmacro openProgramCommandFolder "${KEY}\command" ""
  ${if} $1 == "$INSTDIR\"
    DeleteRegKey HKCU "${KEY}"
  ${endif}
!macroend

; The same for the value that starts the App at sign-in, written by its
; setting (main/windows/window-shell.js), with the state Task Manager keeps.
!macro openProgramForgetSignIn
  !insertmacro openProgramCommandFolder "Software\Microsoft\Windows\CurrentVersion\Run" "OpenProgram"
  ${if} $1 == "$INSTDIR\"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "OpenProgram"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" "OpenProgram"
  ${endif}
!macroend

; List this App among the version store's users (runtime-users.ps1), so the
; last uninstaller knows whether the store is still needed. Only a store that
; already holds a version is touched: a first launch seeds into an empty
; folder, and the worker lists the App itself once it runs. A failure here only
; means the uninstaller later will not offer to delete the store.
!macro customInstall
  !insertmacro openProgramHook runtime-users.ps1 "-Action add"
  Pop $0
  Pop $1
  !insertmacro openProgramMenuEntry "Software\Classes\*\shell\OpenProgram" "%1"
  !insertmacro openProgramMenuEntry "Software\Classes\Directory\shell\OpenProgram" "%V"
  !insertmacro openProgramMenuEntry "Software\Classes\Directory\Background\shell\OpenProgram" "%V"
  !insertmacro openProgramMenuEntry "Software\Classes\Drive\shell\OpenProgram" "%V"
!macroend

; A real uninstall, not the old copy that an upgrade or a reinstall removes
; first (electron-builder passes that one --updated). The worker and its logon
; task run from the version store in the user's state directory, so they would
; outlive the App. Stop them here. The state directory is left as it is:
; conversations, settings and the version store are the user's to keep or
; delete. A worker that will not stop does not block the uninstall.
; The openprogram:// registration, the Explorer menu entries and the start at
; sign-in go with the App; the App's own data goes only when the user says so.
!macro customUnInstall
  ${ifNot} ${isUpdated}
    DetailPrint "Stopping the OpenProgram background worker..."
    !insertmacro openProgramHook remove-background.ps1 ""
    Pop $0
    Pop $1
    ${if} $0 != 0
      DetailPrint "The OpenProgram background worker is still running: $1"
    ${endif}
    ; The last install that used the downloaded runtime versions offers to
    ; delete them. The answer defaults to No, and a silent uninstall keeps
    ; them; ~\.openprogram's conversations, settings and credentials stay.
    !insertmacro openProgramHook runtime-users.ps1 "-Action remove"
    Pop $0
    Pop $1
    ${if} $0 == 10
      MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "No other OpenProgram install uses the downloaded runtime versions (about $1 GB).$\r$\n$\r$\nAlso delete them? Your conversations, settings and credentials are kept." /SD IDNO IDNO keep_runtime
        !insertmacro openProgramHook runtime-users.ps1 "-Action delete"
        Pop $0
        Pop $1
      keep_runtime:
    ${endif}
    ; The App registers openprogram:// for the user each time it starts, so a
    ; second install, or another program, may own the key by now. It is
    ; deleted only when its command, with or without a quote at the start,
    ; runs a program from this folder. The comparison ignores letter case.
    ReadRegStr $0 HKCU "Software\Classes\openprogram\shell\open\command" ""
    StrCpy $1 $0 1
    StrCmp $1 '"' 0 +2
    StrCpy $0 $0 "" 1
    StrLen $1 "$INSTDIR\"
    StrCpy $1 $0 $1
    ${if} $1 == "$INSTDIR\"
      DeleteRegKey HKCU "Software\Classes\openprogram"
    ${endif}
    !insertmacro openProgramForgetMenuEntry "Software\Classes\*\shell\OpenProgram"
    !insertmacro openProgramForgetMenuEntry "Software\Classes\Directory\shell\OpenProgram"
    !insertmacro openProgramForgetMenuEntry "Software\Classes\Directory\Background\shell\OpenProgram"
    !insertmacro openProgramForgetMenuEntry "Software\Classes\Drive\shell\OpenProgram"
    !insertmacro openProgramForgetSignIn
    ; Electron keeps the App's data in the user's %APPDATA% under the package
    ; name, for an install for all users too, so two installs of one user share
    ; it. The page's IndexedDB and localStorage there hold the only copy of file
    ; drafts, unsent messages, bookmarks and appearance; the question names them.
    ${if} $installMode == "all"
      SetShellVarContext current
    ${endif}
    ${if} ${FileExists} "$APPDATA\openprogram-desktop\*.*"
      MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "Also delete the data that the OpenProgram App keeps in this folder?$\r$\n$\r$\n$APPDATA\openprogram-desktop$\r$\n$\r$\nIt holds unsaved file edits, unsent messages, bookmarks, appearance and other App preferences, the window layout, browsing history and the sign-ins in browser tabs. They cannot be recovered. Another OpenProgram App installed for you uses the same folder.$\r$\n$\r$\nConversations, provider settings and credentials in $PROFILE\.openprogram are kept." /SD IDNO IDNO keep_app_data
        RMDir /r "$APPDATA\openprogram-desktop"
      keep_app_data:
    ${endif}
    ${if} $installMode == "all"
      SetShellVarContext all
    ${endif}
  ${endif}
!macroend
