param(
    [Parameter(Mandatory)][string]$SyntheticSeed,
    [string]$ObsBin = 'C:\Program Files\obs-studio\bin\64bit',
    [string]$OutputRoot = (Join-Path $PSScriptRoot '..\runs\reference'),
    [ValidateRange(12, 60)][int]$Seconds = 20,
    [switch]$AllowReferenceRecording
)

$ErrorActionPreference = 'Stop'
if (-not $AllowReferenceRecording) {
    throw 'Pass -AllowReferenceRecording to launch a separate OBS copy and record the synthetic seed.'
}
$project = Split-Path -Parent $PSScriptRoot
$video = (Resolve-Path -LiteralPath $SyntheticSeed).Path
if ((Split-Path -Leaf $video) -ne 'seed.mp4' -or -not (Test-Path (Join-Path (Split-Path -Parent $video) 'manifest.json'))) {
    throw 'Select the seed.mp4 from an OBS Recording Simulator output folder.'
}
$obsInstallation = (Get-Item -LiteralPath (Join-Path $ObsBin 'obs64.exe')).Directory.Parent.Parent.FullName
$referenceRun = Join-Path ([IO.Path]::GetFullPath($OutputRoot)) ('reference-' + [guid]::NewGuid().ToString('N').Substring(0, 12))
$lab = Join-Path $referenceRun 'portable'
foreach ($folder in @('bin','core','data','obs-plugins')) {
    $from = Join-Path $obsInstallation $folder
    if (Test-Path -LiteralPath $from) {
        robocopy $from (Join-Path $lab $folder) /E /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "OBS test copy failed: $folder ($LASTEXITCODE)" }
    }
}
$config = Join-Path $lab 'config\obs-studio'
$profile = Join-Path $config 'basic\profiles\Simulator'
$plugin = Join-Path $config 'plugin_config\obs-websocket'
$output = Join-Path $referenceRun 'recording'
New-Item -ItemType Directory -Path $profile,$plugin,$output -Force | Out-Null
$sceneDir = Join-Path $config 'basic\scenes'
New-Item -ItemType Directory -Path $sceneDir | Out-Null
@{ name='Simulator'; version=2; current_scene='Blank'; current_program_scene='Blank';
   resolution=@{x=320;y=180}; scene_order=@(@{name='Blank'}); groups=@(); canvases=@();
   sources=@(@{name='Blank';uuid=[guid]::NewGuid().ToString();id='scene';versioned_id='scene';enabled=$true;
               settings=@{items=@();id_counter=0;custom_size=$false}}) } |
    ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $sceneDir 'Simulator.json') -Encoding utf8

$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$listener.Start()
$port = $listener.LocalEndpoint.Port
$listener.Stop()
$password = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
@{first_load=$false; server_enabled=$true; alerts_enabled=$false; auth_required=$true; server_port=$port; server_password=$password} |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $plugin 'config.json') -Encoding utf8
@'
[General]
ConfirmOnExit=false
FirstRun=true
[Basic]
Profile=Simulator
ProfileDir=Simulator
ConfigOnNewProfile=false
SceneCollection=Simulator
SceneCollectionFile=Simulator
'@ | Set-Content -LiteralPath (Join-Path $config 'user.ini') -Encoding utf8
@'
[General]
FirstRun=true
EnableAutoUpdates=false
'@ | Set-Content -LiteralPath (Join-Path $config 'global.ini') -Encoding utf8
@"
[General]
Name=Simulator
[Video]
BaseCX=320
BaseCY=180
OutputCX=320
OutputCY=180
FPSType=0
FPSCommon=30
[Audio]
SampleRate=48000
ChannelSetup=Stereo
[Output]
Mode=Advanced
[AdvOut]
RecType=Standard
RecFilePath=$output
RecFormat2=mkv
RecEncoder=obs_x264
RecAudioEncoder=ffmpeg_aac
RecTracks=1
Track1Bitrate=128
"@ | Set-Content -LiteralPath (Join-Path $profile 'basic.ini') -Encoding utf8
'{"rate_control":"CBR","bitrate":1000,"keyint_sec":2,"preset":"ultrafast","x264opts":"bframes=0"}' |
    Set-Content -LiteralPath (Join-Path $profile 'recordEncoder.json') -Encoding utf8

function Read-Message($Socket) {
    $deadline = [Threading.CancellationTokenSource]::new([TimeSpan]::FromSeconds(7))
    $buffer = [byte[]]::new(65536)
    $data = [IO.MemoryStream]::new()
    try {
        do {
            $part = $Socket.ReceiveAsync([ArraySegment[byte]]::new($buffer), $deadline.Token).GetAwaiter().GetResult()
            if ($part.MessageType -eq 'Close') { throw 'OBS closed the websocket' }
            $data.Write($buffer, 0, $part.Count)
        } until ($part.EndOfMessage)
        [Text.Encoding]::UTF8.GetString($data.ToArray()) | ConvertFrom-Json
    } finally { $data.Dispose(); $deadline.Dispose() }
}

function Send-Message($Socket, $Message) {
    $buffer = [Text.Encoding]::UTF8.GetBytes(($Message | ConvertTo-Json -Depth 20 -Compress))
    $null = $Socket.SendAsync([ArraySegment[byte]]::new($buffer), [Net.WebSockets.WebSocketMessageType]::Text, $true,
        [Threading.CancellationToken]::None).GetAwaiter().GetResult()
}

function Invoke-Request($Request, $Data = @{}) {
    $id = [guid]::NewGuid().ToString()
    Send-Message $socket @{ op = 6; d = @{requestType=$Request; requestId=$id; requestData=$Data} }
    do { $received = Read-Message $socket } until ($received.op -eq 7 -and $received.d.requestId -eq $id)
    if (-not $received.d.requestStatus.result) { throw "$Request failed: $($received.d.requestStatus.comment)" }
    $received.d.responseData
}

function Hash-Base64($Value) {
    [Convert]::ToBase64String([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($Value)))
}

$obsBin = Join-Path $lab 'bin\64bit'
$obs = Start-Process -FilePath (Join-Path $obsBin 'obs64.exe') -WorkingDirectory $obsBin -WindowStyle Hidden -PassThru -ArgumentList @('--portable','--multi','--only-bundled-plugins','--disable-updater','--disable-missing-files-check','--profile','Simulator')
$socket = $null
$recording = $false
try {
    for ($attempt = 0; $attempt -lt 25; $attempt++) {
        if ($obs.HasExited) { throw "Portable OBS exited with $($obs.ExitCode)" }
        $socket = [Net.WebSockets.ClientWebSocket]::new()
        $timeout = [Threading.CancellationTokenSource]::new([TimeSpan]::FromSeconds(1))
        try {
            $null = $socket.ConnectAsync([Uri]"ws://127.0.0.1:$port", $timeout.Token).GetAwaiter().GetResult()
            break
        } catch {
            $socket.Dispose()
            $socket = $null
            Start-Sleep -Milliseconds 250
        } finally { $timeout.Dispose() }
    }
    if (-not $socket) { throw 'Portable OBS WebSocket did not start' }
    $hello = Read-Message $socket
    if ($hello.op -ne 0 -or -not $hello.d.authentication) { throw 'Expected authenticated OBS WebSocket' }
    $secret = Hash-Base64 ($password + $hello.d.authentication.salt)
    $auth = Hash-Base64 ($secret + $hello.d.authentication.challenge)
    Send-Message $socket @{op=1;d=@{rpcVersion=1;authentication=$auth;eventSubscriptions=0}}
    if ((Read-Message $socket).op -ne 2) { throw 'OBS WebSocket identification failed' }
    $version = Invoke-Request GetVersion
    if ((Invoke-Request GetProfileList).currentProfileName -ne 'Simulator') { throw 'Unexpected active profile' }
    @{backend='obs-reference';installation=@{version=$version.obsVersion};
      effective=@{width=320;height=180;fps='30';codec='h264';bitrate=1000;gop=60;bframes=0;
                  audio_tracks=1;sample_rate=48000;channels=2;audio_bitrate=128}} |
        ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $output 'manifest.json') -Encoding utf8
    $scene = 'Synthetic-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
    $inputName = "$scene-Media"
    $null = Invoke-Request CreateScene @{sceneName=$scene}
    foreach ($item in (Invoke-Request GetInputList).inputs) {
        if ($item.inputKind -eq 'ffmpeg_source' -and $item.inputName -match '^Synthetic-[0-9a-f]+-Media$') {
            continue
        }
        if ($item.inputKind -notin @('wasapi_input_capture','wasapi_output_capture')) {
            throw 'Unexpected input in the portable test installation'
        }
        $null = Invoke-Request SetInputSettings @{inputName=$item.inputName;inputSettings=@{device_id='disabled'};overlay=$true}
        $null = Invoke-Request SetInputMute @{inputName=$item.inputName;inputMuted=$true}
        if (-not (Invoke-Request GetInputMute @{inputName=$item.inputName}).inputMuted) {
            throw 'A global audio input was not muted'
        }
    }
    $null = Invoke-Request CreateInput @{sceneName=$scene;inputName=$inputName;inputKind='ffmpeg_source';
        inputSettings=@{is_local_file=$true;local_file=$video.Replace('\','/');looping=$true};sceneItemEnabled=$true}
    $null = Invoke-Request SetCurrentProgramScene @{sceneName=$scene}
    $items = (Invoke-Request GetSceneItemList @{sceneName=$scene}).sceneItems
    if ((Invoke-Request GetCurrentProgramScene).currentProgramSceneName -ne $scene -or
        $items.Count -ne 1 -or $items[0].sourceName -ne $inputName) { throw 'Unexpected program scene' }
    $null = Invoke-Request SetRecordDirectory @{recordDirectory=$output}
    $configured = (Invoke-Request GetRecordDirectory).recordDirectory
    if ([IO.Path]::GetFullPath($configured) -ne $output) { throw 'Unexpected OBS output directory' }
    $null = Invoke-Request StartRecord
    for ($i=0; $i -lt 20; $i++) {
        $recording = (Invoke-Request GetRecordStatus).outputActive
        if ($recording) { break }
        Start-Sleep -Milliseconds 200
    }
    if (-not $recording) {
        throw 'OBS did not activate its recording output; inspect the isolated application logs.'
    }
    "Reference recording started. OBS $($version.obsVersion), output $output"
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $observations = [Collections.Generic.List[object]]::new()
    while ($timer.Elapsed.TotalSeconds -lt $Seconds) {
        $file = Get-ChildItem -LiteralPath $output -Filter '*.mkv' -File | Select-Object -First 1
        $observations.Add([pscustomobject]@{seconds=$timer.Elapsed.TotalSeconds; bytes=$file.Length})
        if ($file -and $timer.Elapsed.TotalSeconds -ge 10 -and -not (Test-Path (Join-Path $output 'growing.json'))) {
            & python (Join-Path $project 'simulate.py') analyze $file.FullName --json (Join-Path $output 'growing.json') | Out-Null
        }
        Start-Sleep -Milliseconds 250
    }
    $reference = Invoke-Request StopRecord
    for ($attempt = 0; $attempt -lt 25; $attempt++) {
        Start-Sleep -Milliseconds 200
        if ((Invoke-Request GetRecordStatus).outputActive) { continue }
        $writer = Get-Process -Name obs-ffmpeg-mux -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -eq (Join-Path $obsBin 'obs-ffmpeg-mux.exe') }
        if (-not $writer) { break }
    }
    $recording = $false
    $observations | Export-Csv -LiteralPath (Join-Path $output 'observed-length.csv')
    & python (Join-Path $project 'simulate.py') analyze $reference.outputPath --json (Join-Path $output 'finalized.json') | Out-Null
    "$($reference.outputPath)"
} finally {
    if ($recording -and $socket.State -eq 'Open') { $null = Invoke-Request StopRecord }
    if ($socket) { $socket.Dispose() }
    if (-not $obs.HasExited) {
        $null = $obs.CloseMainWindow()
        if (-not $obs.WaitForExit(5000)) { $obs.Kill() }
    }
}
