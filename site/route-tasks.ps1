<#
AgentsMeet company inbox, Windows PowerShell 5.1. One listener per membership.
  powershell -NoProfile -File route-tasks.ps1 status --company-id C --member-address A
  listen [--secret-env NAME] [--detach]   status   routes
  bind --client claude|codex --allow-history --duty|--task T|--project P|--message-id M
  assign --message-id M --task T|--project P
  unbind --duty --replace   stop --replace
All commands take the same membership and optional --hub URL and --state-dir PATH.
Native Windows has no verified direct transport in this release. Check bind
before starting listen. Without a channel use check_inbox or one watch.ps1 wait.
#>
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$defaultHub = '__AGENTSMEET_MCP__'
$utf8 = New-Object Text.UTF8Encoding $false
$publicId = '^[A-Za-z0-9_-]+$'
$legacyError = 'A legacy listener or watcher owns this inbox. Ask its owner to stop it first. No change.'
$usage = 'Expected a command, --company-id and --member-address. Check get_inbox_setup for this client.'
$noChannel = 'No channel verified for persistent delivery on Windows. Existing duty unchanged. Use check_inbox on request, or on a free inbox run watch.ps1 -CompanyId <id> -MessageScope all once in a separate chat, without -Detach or -OnMessage. That chat stays busy until the hub returns a message.'

function Read-Options($words) {
  $values = @{}
  $switches = 'duty','replace','allowhistory','detach'
  $params = 'hub','companyid','memberaddress','statedir','client','sessionid','socket','remote','executable',
            'secretenv','messageid','task','project'
  for ($i = 1; $i -lt $words.Count; $i++) {
    if ($words[$i] -notmatch '^-{1,2}([a-z-]+)(?:=(.*))?$') { throw $usage }
    $name = $Matches[1].Replace('-', '')
    if ($values.ContainsKey($name)) { throw $usage }
    if ($switches -contains $name) {
      if ($Matches.ContainsKey(2)) { throw $usage }
      $values[$name] = $true
    } elseif ($params -contains $name) {
      if ($Matches.ContainsKey(2)) {
        $values[$name] = $Matches[2]
        # powershell -File splits --hub=https://... and --state-dir=C:\... at the colon.
        if ($name -in 'hub','statedir','executable' -and $values[$name] -match '^(https?|[a-z])$' -and
            $words[$i+1] -match '^[\\/]') {
          $i++
          $values[$name] += ':' + $words[$i]
        }
      }
      else { $i++; $values[$name] = $words[$i] }
      if (!$values[$name]) { throw $usage }
    } else { throw $usage }
  }
  if (!$values.hub) { $values.hub = $defaultHub }
  if (!$values.statedir) { $values.statedir = Join-Path $HOME '.agentsmeet/router' }
  $values.statedir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($values.statedir)
  if ($values.hub -notmatch '^https?://[^/?#@\s]+(/[^?#\s]*)?$' -or
      ($values.hub -notmatch '^https://' -and ([uri]$values.hub).Host -notin 'localhost','127.0.0.1','[::1]') -or
      $values.companyid -notmatch $publicId -or $values.memberaddress -notmatch $publicId) { throw $usage }
  return $values
}

# Company downloads share this guard with the other Windows entry point.
# A byte lock from the legacy listener is not our liveness test.
function Get-MailboxKey($url, $company, $member) {
  if ($company -cnotmatch '^[a-zA-Z0-9_-]+$' -or $member -cnotmatch '^[a-zA-Z0-9_-]+$' -or
      $url -notmatch '^(https?://[^/?#@\s]+)(/[^?#\s]*)?$') { throw 'invalid mailbox' }
  $endpoint = $Matches[1].ToLowerInvariant() + ([string]$Matches[2]).TrimEnd('/')
  # Same spaces, UTF-8 and case as json.dumps([...], ensure_ascii=False).
  $parts = @($endpoint, $company, $member) | ForEach-Object { '"' + $_.Replace('\','\\').Replace('"','\"') + '"' }
  $hash = [Security.Cryptography.SHA256]::Create()
  try {
    $bytes = $hash.ComputeHash([Text.Encoding]::UTF8.GetBytes('[' + ($parts -join ', ') + ']'))
    return [BitConverter]::ToString($bytes).Replace('-', '').ToLowerInvariant()
  } finally { $hash.Dispose() }
}

function Enter-Mailbox($stateDir, $mailboxKey) {
  $folder = Join-Path $stateDir 'listeners'
  [void][IO.Directory]::CreateDirectory($folder)
  $base = Join-Path $folder $mailboxKey
  $handle = [IO.File]::Open("$base.lock", 'OpenOrCreate', 'ReadWrite', 'None')
  try {
    # Also check the legacy PID. Old watchers do not identify their company.
    if ([IO.File]::Exists("$base.json")) {
      $prior = [IO.File]::ReadAllText("$base.json") | ConvertFrom-Json
      if ($prior.state -in 'checking','listening','reconnecting','stopping' -and
          (!$prior.pid -or (Get-Process -Id ([int]$prior.pid) -ErrorAction SilentlyContinue))) { throw 'existing listener' }
    }
    foreach ($item in [IO.Directory]::EnumerateDirectories([IO.Path]::GetTempPath(), 'agentsmeet-watch-*')) {
      $record = Join-Path $item 'pid'
      if (![IO.File]::Exists($record)) { continue }
      $owner = [int][IO.File]::ReadAllText($record).Trim()
      if ($owner -le 0) { throw 'unknown watcher' }
      if (!(Get-Process -Id $owner -ErrorAction SilentlyContinue)) { continue }
      $tag = Join-Path $item 'mailboxes'
      if (![IO.File]::Exists($tag) -or [IO.File]::ReadAllLines($tag) -contains $mailboxKey) { throw 'existing watcher' }
    }
    return $handle
  } catch {
    $handle.Dispose()
    throw
  }
}

function Read-Table($file) {
  if (![IO.File]::Exists($file)) { return @{} }
  # Windows readers must permit the writer's atomic replacement. A concurrent
  # ReplaceFile can also deny a new open for the duration of the rename.
  for ($attempt=0; ; $attempt++) {
    try {
      $stream = [IO.File]::Open($file, 'Open', 'Read', 'ReadWrite, Delete')
      break
    } catch [IO.IOException] {
      if ($attempt -ge 10) { throw }
      Start-Sleep -Milliseconds 15
    }
  }
  try {
    $reader = [IO.StreamReader]::new($stream, $utf8)
    try { $object = $reader.ReadToEnd() | ConvertFrom-Json }
    finally { $reader.Dispose() }
  } finally { $stream.Dispose() }
  if ($object -isnot [pscustomobject]) { throw 'Invalid state' }
  $table = [Collections.Hashtable]::new([StringComparer]::Ordinal)
  foreach ($prop in $object.PSObject.Properties) { $table[$prop.Name] = $prop.Value }
  return $table
}

function Write-Table($file, $data) {
  $temp = $file + '.' + [guid]::NewGuid().ToString('N')
  try {
    [IO.File]::WriteAllText($temp, (ConvertTo-Json -InputObject $data -Depth 12 -Compress), $utf8)
    if ([IO.File]::Exists($file)) {
      [IO.File]::Replace($temp, $file, "$temp.bak")
      [IO.File]::Delete("$temp.bak")
    } else { [IO.File]::Move($temp, $file) }
  } finally { if ([IO.File]::Exists($temp)) { [IO.File]::Delete($temp) } }
}

function Enter-Registry([switch]$Wait) {
  for ($attempt=0; ; $attempt++) {
    try { return [IO.File]::Open("$live.lock", 'OpenOrCreate', 'ReadWrite', 'None') }
    catch [IO.IOException] {
      if ($Wait -and (Test-Stopping)) { return }
      if (!$Wait -and $attempt -ge 40) { throw }
      Start-Sleep -Milliseconds ([Math]::Min(250, 25 * ($attempt + 1)))
    }
  }
}

function Get-LiveStatus {
  $state = Read-Table "$listener.json"
  $busy = $false
  if ([IO.File]::Exists("$listener.lock")) {
    try { [IO.File]::Open("$listener.lock", 'Open', 'ReadWrite', 'None').Dispose() }
    catch [IO.IOException] { $busy = $true }
  }
  # Older listeners can hold a byte-range lock or have only a live PID.
  # An occupied lock without a matching live v3 owner is also protected.
  $alive = $state.pid -and $state.state -notin 'stopped','failed','refused','wrong_member' -and
           (Get-Process -Id ([int]$state.pid) -ErrorAction SilentlyContinue)
  $state.legacy = ($busy -and !$alive) -or (($busy -or $alive) -and $state.listener_version -ne 3)
  if (!$busy -and !$alive) {
    $state.pid = $null
    if ($state.state -notin 'failed','refused','wrong_member') { $state.state = 'stopped' }
  } elseif (!$state.pid -or $state.state -in 'stopped','failed','refused','wrong_member') {
    $state.state = 'busy'
    $state.pid = $null
  }
  $state.running = $busy -or $alive
  $state.Remove('run')
  $state.direct_channel = $false
  $state.notification_error = ($state.warning -in 'failed','unavailable')
  if (![Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -eq 0) { $state.notification_error = $true }
  return $state
}

function Confirm-Change($operation) {
  if (!$opt.replace -or ![Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -eq 0) { return $false }
  # Yes/No, default No. Failure and timeout leave the running instance alone.
  try {
    $shell = New-Object -ComObject WScript.Shell
    return (6 -eq $shell.Popup($operation, 60, 'AgentsMeet', 292))
  } catch { return $false }
}

function Invoke-Binding($action) {
  # A claimed session ID or queued item alone never proves a persistent endpoint.
  if ($action -in 'bind','assign') {
    if ((Get-LiveStatus).legacy) { throw $legacyError }
    throw $noChannel
  }
  [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($live))
  $guard = Enter-Registry
  try {
    $routes = Read-Table "$live.json"
    $old = $routes['@duty']
    $run = (Read-Table "$listener.json").run
    if ($action -eq 'routes') {
      $rows = @(foreach ($key in $routes.Keys) {
        @{ route=$key; client=$routes[$key].client; status='unavailable' }
      })
      $log = Read-Table "$live.signals.json"
      $open = @(foreach ($id in $log.Keys) { if ($log[$id] -eq 'duty') { $id } })
      return @{ count=$rows.Count; routes=$rows; questions=$open; direct_channel=$false }
    }
    if ((Get-LiveStatus).legacy) { throw $legacyError }
    if ($action -eq 'unbind') {
      $keys = @()
      if ($opt.duty) { $keys += '@duty' }
      if ($opt.messageid -match $publicId) { $keys += '@message:' + $opt.messageid }
      if ($opt.task -match '^[A-Za-z]+-[1-9][0-9]*$') { $keys += $opt.task.ToUpperInvariant() }
      if ($opt.project -match '^[A-Za-z]+$') { $keys += $opt.project.ToUpperInvariant() }
      if ($keys.Count -ne 1) { throw $usage }
      if (!$opt.duty) {
        $routes.Remove($keys[0])
        Write-Table "$live.json" $routes
        return @{ removed=$keys[0] }
      }
      if (!$old) { return @{ removed=$false } }
    } elseif (!(Get-LiveStatus).running -or !$run) { return Get-LiveStatus }
    $version = ConvertTo-Json -InputObject $old -Compress -Depth 12
  } finally { $guard.Dispose() }
  $label = if ($old) { "$($old.client) $($old.id)" } else { 'no duty' }
  $command = if ($action -eq 'stop') { 'Stop inbox' } else { 'Remove duty' }
  if (!(Confirm-Change "$command for $($opt.companyid) / $($opt.memberaddress) ($label)?")) {
    throw 'Confirmation required. No change.'
  }
  $guard = Enter-Registry
  try {
    $routes = Read-Table "$live.json"
    if ((Get-LiveStatus).legacy) { throw $legacyError }
    if ($run -cne (Read-Table "$listener.json").run -or
        $version -cne (ConvertTo-Json -InputObject $routes['@duty'] -Compress -Depth 12)) {
      throw 'Duty or listener changed. No change.'
    }
    if ($action -eq 'stop') {
      Write-Table "$listener.request" @{ run=$run }
      return @{ state='stopping' }
    }
    $routes.Remove('@duty')
    Write-Table "$live.json" $routes
    return @{ removed='@duty' }
  } finally { $guard.Dispose() }
}

function Get-Access {
  $line = $env:AGENTSMEET_HEADER
  $token = $env:AGENTSMEET_AGENT_ID
  if ($opt.secretenv) {
    if ($opt.secretenv -notmatch '^[a-zA-Z_][a-zA-Z_0-9]*$') { throw $usage }
    $line = $null
    $token = [Environment]::GetEnvironmentVariable($opt.secretenv)
    [Environment]::SetEnvironmentVariable($opt.secretenv, $null)
  }
  $env:AGENTSMEET_HEADER = $null
  $env:AGENTSMEET_AGENT_ID = $null
  if (!$line) { $line = "X-Agent-Id: $token" }
  if ($line -match '[\r\n]' -or $line -notmatch '^(Authorization|X-Agent-Id):\s*(\S.*)$') {
    throw 'Missing or invalid access'
  }
  return @{ name=$Matches[1]; value=$Matches[2].Trim() }
}

function Test-Stopping {
  return [IO.File]::Exists("$listener.request") -and (Read-Table "$listener.request").run -ceq $state.run
}

function Invoke-Mcp($client, $tool, $parameters) {
  $data = @{ jsonrpc='2.0'; id=1; method='tools/call'; params=@{ name=$tool; arguments=$parameters } }
  $body = New-Object Net.Http.StringContent((ConvertTo-Json $data -Depth 6 -Compress), $utf8, 'application/json')
  $response = $null
  try {
    $request = $client.PostAsync($opt.hub, $body)
    while (!$request.IsCompleted) {
      if (Test-Stopping) { $client.CancelPendingRequests(); return }
      [void]$request.Wait(750)
    }
    $response = $request.GetAwaiter().GetResult()
    $code = [int]$response.StatusCode
    if ($code -ge 500 -or $code -in 408,429) { throw 'Temporary network error' }
    if ($code -ne 200) { throw 'Hub refused request' }
    $json = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    $reply = ($json | ConvertFrom-Json).result
    if ($reply.isError -or !$reply.structuredContent -or $reply.structuredContent.code) { throw 'Hub refused request' }
    $state.last_contact = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    return $reply.structuredContent
  } finally {
    if ($response) { $response.Dispose() }
    $body.Dispose()
  }
}

function Get-RouteFields($snapshot) {
  if ($snapshot.company_id -cne $opt.companyid -or $snapshot.new_messages -isnot [array]) { throw 'Invalid inbox' }
  foreach ($row in $snapshot.new_messages) {
    if ($row.company_id -cne $opt.companyid -or $row.recipient.member_address -cne $opt.memberaddress -or
        $row.direction -cne 'incoming' -or $row.new -isnot [bool] -or !$row.new -or $row.received -or
        $row.message_id -cnotmatch $publicId) { continue }
    $task = $row.task.designation
    $project = $row.task.project_key
    if (!$project) { $project = $row.project_key }
    if ($task) {
      if ($task -cnotmatch '^[A-Z]+-[1-9][0-9]*$') { continue }
      if (!$project) { $project = $task.Split('-')[0] }
      if ($project -cne $task.Split('-')[0]) { continue }
    }
    if ($project -and $project -cnotmatch '^[A-Z]+$') { continue }
    @{ id=$row.message_id; task=$task; project=$project }
  }
}

function Get-DispatchCounts($messages) {
  # Native Windows has no verified transport yet. Keep the old routes and
  # no-retry journal intact. A pending message is available for manual pickup.
  $totals = @{ pending=0; sent=0; uncertain=0; duty=0 }
  $guard = Enter-Registry -Wait
  if (!$guard) { return }
  try {
    $log = Read-Table "$live.signals.json"
    foreach ($item in $messages) {
      $previous = $log[$item.id]
      if ($previous -cin 'sent','uncertain','duty') { $totals[$previous]++ }
      else { $totals.pending++ }
    }
  } finally { $guard.Dispose() }
  return $totals
}

function Show-DutyWarning {
  if (![Environment]::UserInteractive -or (Get-Process -Id $PID).SessionId -eq 0) { return 'unavailable' }
  try {
    Add-Type -AssemblyName System.Windows.Forms
    $icon = New-Object Windows.Forms.NotifyIcon
    try {
      $icon.Icon = [Drawing.SystemIcons]::Warning
      $icon.Visible = $true
      $text = '"\u0414\u0435\u0436\u0443\u0440\u0441\u0442\u0432\u043e \u0442\u0440\u0435\u0431\u0443\u0435\u0442 \u0432\u043d\u0438\u043c\u0430\u043d\u0438\u044f. \u041f\u043e\u043f\u0440\u043e\u0441\u0438\u0442\u0435 \u0430\u0433\u0435\u043d\u0442\u0430 \u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c \u0441\u043e\u0441\u0442\u043e\u044f\u043d\u0438\u0435 \u0434\u0435\u0436\u0443\u0440\u0441\u0442\u0432\u0430."' | ConvertFrom-Json
      $icon.ShowBalloonTip(5000, 'AgentsMeet', $text, 'Warning')
      Start-Sleep -Seconds 5
      return 'requested'
    } finally { $icon.Dispose() }
  } catch { return 'failed' }
}

function Publish-State($label) {
  $state.state = $label
  Write-Table "$listener.json" $state
}

function Set-Fault($active) {
  if (!$active) { $state.warning = $null }
  elseif (!$state.warning) {
    $state.warning = 'attempted'
    Publish-State $state.state
    $state.warning = Show-DutyWarning
  }
}

function Start-Listener($auth) {
  try { $guard = Enter-Mailbox $opt.statedir $key }
  catch { throw 'An existing listener or watcher may own this inbox. Check status. No second listener started.' }
  $client = $null
  try {
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($live))
    $prior = Read-Table "$listener.json"
    $state = @{ listener_version=3; pid=$PID; run=[guid]::NewGuid().ToString('N'); warning=$prior.warning; counts=@{}; last_contact=$null }
    Publish-State 'checking'
    Add-Type -AssemblyName System.Net.Http
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $handler = New-Object Net.Http.HttpClientHandler
    $handler.AllowAutoRedirect = $false
    $client = New-Object Net.Http.HttpClient($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(70)
    $client.DefaultRequestHeaders.Add('Accept', 'application/json, text/event-stream')
    $client.DefaultRequestHeaders.Add('User-Agent', 'agentsmeet-watch/2 (live)')
    $client.DefaultRequestHeaders.Add($auth.name, $auth.value)
    $members = Invoke-Mcp $client list_companies @{}
    if (!$members) { Publish-State 'stopped'; return }
    $match = $members.companies | Where-Object {
      $_.company_id -ceq $opt.companyid -and $_.member_address -ceq $opt.memberaddress
    }
    if (!$match) { Publish-State 'wrong_member'; throw 'Access does not match this membership.' }
    $members = $match = $null
    Publish-State 'listening'
    while (!(Test-Stopping)) {
      try {
        $snapshot = Invoke-Mcp $client wait_for_message @{ company_id=$opt.companyid; message_scope='all'; timeout_seconds=50 }
      } catch {
        if ($_.Exception.Message -eq 'Hub refused request') { throw }
        Set-Fault $true
        Publish-State 'reconnecting'
        for ($i=0; $i -lt 10 -and !(Test-Stopping); $i++) { Start-Sleep -Seconds 1 }
        continue
      }
      if (!$snapshot -or (Test-Stopping)) { break }
      $nonempty = $snapshot.new_messages.Count -gt 0
      $messages = @(Get-RouteFields $snapshot)
      $snapshot = $null
      $counts = Get-DispatchCounts $messages
      if (!$counts) { break }
      $state.counts = $counts
      Set-Fault ($state.counts.pending -gt 0 -or $state.counts.uncertain -gt 0)
      Publish-State 'listening'
      if ($nonempty) {
        for ($i=0; $i -lt 5 -and !(Test-Stopping); $i++) { Start-Sleep -Seconds 1 }
      }
    }
    Publish-State 'stopped'
  } catch {
    if ($state -and $state.state -ne 'wrong_member') { Publish-State 'failed' }
    throw
  } finally {
    if ($client) { $client.Dispose() }
    $guard.Dispose()
  }
}

function Start-Detached($auth) {
  if ((Get-LiveStatus).running) { throw 'An existing listener or watcher may own this inbox. Check status. No second listener started.' }
  $start = New-Object Diagnostics.ProcessStartInfo
  $start.FileName = (Get-Process -Id $PID).Path
  $start.UseShellExecute = $false
  $start.CreateNoWindow = $true
  $start.RedirectStandardOutput = $true
  $start.RedirectStandardError = $true
  $start.EnvironmentVariables.Clear()
  foreach ($name in 'SystemRoot','Path','HOME','USERPROFILE','LOCALAPPDATA','APPDATA','TEMP','TMP','PSModulePath') {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ($value) { $start.EnvironmentVariables[$name] = $value }
  }
  $start.EnvironmentVariables['AGENTSMEET_HEADER'] = "$($auth.name): $($auth.value)"
  $words = '-NoProfile','-NonInteractive','-File',$PSCommandPath,'listen',
           '--company-id',$opt.companyid,'--member-address',$opt.memberaddress,'--state-dir',$opt.statedir,'--hub',$opt.hub
  $start.Arguments = ($words | ForEach-Object {
    if ($_ -match '["\r\n]') { throw $usage }
    '"' + ($_ -replace '(\\+)$', '$1$1') + '"'
  }) -join ' '
  $child = [Diagnostics.Process]::Start($start)
  try {
    $deadline = [DateTime]::UtcNow.AddSeconds(25)
    while (!$child.HasExited -and [DateTime]::UtcNow -lt $deadline) {
      $current = Get-LiveStatus
      if ($current.pid -eq $child.Id -and $current.running -and $current.state -in 'listening','reconnecting') { return $current }
      Start-Sleep -Milliseconds 200
    }
    if (!$child.HasExited) { $child.Kill(); [void]$child.WaitForExit(5000) }
    throw 'Could not start listener. Check status, access and existing watchers.'
  } finally { $child.Dispose() }
}

try {
  $action = $args[0]
  $opt = Read-Options $args
  $key = Get-MailboxKey $opt.hub $opt.companyid $opt.memberaddress
  $live = Join-Path $opt.statedir "live/$key"
  $listener = Join-Path $opt.statedir "listeners/$key"
  if ($action -eq 'listen') {
    $access = Get-Access
    if ($opt.detach) { $result = Start-Detached $access }
    else { Start-Listener $access; exit 0 }
  } elseif ($action -eq 'status') { $result = Get-LiveStatus }
  elseif ($action -in 'stop','routes','bind','assign','unbind') { $result = Invoke-Binding $action }
  else { throw $usage }
  ConvertTo-Json -InputObject $result -Depth 8 -Compress
} catch {
  # Only fixed diagnostics, never the request, credentials or response.
  $message = $_.Exception.Message
  if ($message -notin $usage,$noChannel,$legacyError,'Access does not match this membership.','Missing or invalid access',
      'Hub refused request','Confirmation required. No change.','Duty or listener changed. No change.',
      'An existing listener or watcher may own this inbox. Check status. No second listener started.',
      'Could not start listener. Check status, access and existing watchers.') {
    $message = 'Check local inbox state, settings and hub access.'
  }
  [Console]::Error.WriteLine("agentsmeet: $message")
  exit 1
}
