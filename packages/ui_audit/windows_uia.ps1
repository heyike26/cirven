param(
    [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$ProcessId,
    [Parameter(Mandatory=$true)][ValidateRange(100,30000)][int]$TimeoutMs
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
$spec = [Console]::In.ReadToEnd() | ConvertFrom-Json
$cases = @($spec.cases)
if ($spec.discover -or @($cases | Where-Object { $null -ne $_.PSObject.Properties['windows'] }).Count) {
    Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class CirvenVisibleWindows {
    private delegate bool Enumerator(IntPtr window, IntPtr argument);
    [DllImport("user32.dll")] private static extern bool EnumWindows(Enumerator callback, IntPtr argument);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr window, uint flag);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] private static extern int GetClassName(IntPtr window, StringBuilder name, int length);
    public static bool IsTopLevel(IntPtr window) { return GetAncestor(window, 2) == window; }
    public static string ClassName(IntPtr window) {
        var name = new StringBuilder(256);
        GetClassName(window, name, name.Capacity);
        return name.ToString();
    }
    public static IntPtr[] OwnedBy(uint pid) {
        var handles = new List<IntPtr>();
        EnumWindows((window, _) => {
            uint process;
            GetWindowThreadProcessId(window, out process);
            if (process == pid && IsWindowVisible(window)) handles.Add(window);
            return true;
        }, IntPtr.Zero);
        return handles.ToArray();
    }
}
'@
}
$clock = [System.Diagnostics.Stopwatch]
$element = [System.Windows.Automation.AutomationElement]
$walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
$children = [System.Windows.Automation.TreeScope]::Children
$descendants = [System.Windows.Automation.TreeScope]::Descendants
$process = Get-Process -Id $ProcessId
$born = $process.StartTime.ToUniversalTime()
$exe = $process.Path
if (!$exe) { throw 'Process executable is unavailable' }
$pidCondition = [System.Windows.Automation.PropertyCondition]::new($element::ProcessIdProperty, $ProcessId)
$identity = @{pid=$ProcessId; birth=$born.ToString('o'); executable=$exe}
if ($spec.expected_process -and ($spec.expected_process.birth -cne $identity.birth -or
    $spec.expected_process.executable -cne $identity.executable -or $spec.expected_process.pid -ne $ProcessId)) {
    throw 'Target process changed since the previous native batch'
}

function Assert-Process {
    $current = Get-Process -Id $ProcessId
    if ($born -ne $current.StartTime.ToUniversalTime() -or $exe -cne $current.Path) {
        throw 'Target process identity changed'
    }
}

function Match-Condition($selector) {
    if ($selector.id) {
        return [System.Windows.Automation.PropertyCondition]::new($element::AutomationIdProperty, [string]$selector.id)
    }
    if ($selector.name) {
        return [System.Windows.Automation.PropertyCondition]::new($element::NameProperty, [string]$selector.name)
    }
    throw 'A native target requires an AutomationId or Name'
}

function Test-Visibility($node) {
    return ($node -and !$node.Current.IsOffscreen -and !$node.Current.BoundingRectangle.IsEmpty)
}

function Find-Window($selector) {
    $condition = [System.Windows.Automation.AndCondition]::new($pidCondition, (Match-Condition $selector))
    $elapsed = $clock::StartNew()
    do {
        Assert-Process
        if ($strict) {
            $visible = @(Get-VisibleWindows | Where-Object {
                if ($selector.id) { $_.Current.AutomationId -ceq $selector.id }
                else { $_.Current.Name -ceq $selector.name }
            })
        } else {
            $visible = @($element::RootElement.FindAll($children, $condition) | Where-Object { Test-Visibility $_ })
        }
        if ($visible.Count -gt 1) { throw 'Multiple visible native windows match the selected identity' }
        if ($visible.Count -eq 1) { return $visible[0] }
        Start-Sleep -Milliseconds 50
    } while ($elapsed.ElapsedMilliseconds -lt $TimeoutMs)
    throw 'The expected native window was not visible'
}

function Find-Control($window, $selector) {
    $nodes = @($window.FindAll($descendants, (Match-Condition $selector)) | Where-Object {
        Test-ControlScope $window $_
    })
    if ($nodes.Count -gt 1) { throw 'Multiple native controls match the selected identity' }
    if ($nodes.Count -eq 1) { return $nodes[0] }
}

function Test-ControlScope($window, $node) {
    $expected = $window.Current.NativeWindowHandle
    while ($node) {
        $props = $node.Current
        if ($props.ProcessId -ne $ProcessId) { return $false }
        $handle = $props.NativeWindowHandle
        if ($handle -eq $expected) { return $true }
        if ($handle) {
            $outerWindow = if ($strict) { [CirvenVisibleWindows]::IsTopLevel([IntPtr]$handle) }
                else { $props.ControlType -eq [System.Windows.Automation.ControlType]::Window }
            if ($outerWindow) { return $false }
        }
        $node = $walker.GetParent($node)
    }
    return $false
}

function Confirm-Window($window, $handle) {
    Assert-Process
    if (!$handle -or $window.Current.ProcessId -ne $ProcessId -or $window.Current.NativeWindowHandle -ne $handle) {
        throw 'The original native window identity changed'
    }
}


function Get-VisibleWindows {
    foreach ($hwnd in [CirvenVisibleWindows]::OwnedBy($ProcessId)) {
        try {
            $candidate = $element::FromHandle($hwnd)
            if ($candidate.Current.ProcessId -eq $ProcessId -and (Test-Visibility $candidate)) { $candidate }
        } catch [System.Windows.Automation.ElementNotAvailableException], [System.ArgumentException] {
            # A window can disappear between enumeration and UIA binding.
        }
    }
}

function Observe-Windows($step) {
    Assert-Process
    foreach ($visible in Get-VisibleWindows) {
        $handle = $visible.Current.NativeWindowHandle
        $type = $visible.Current.ControlType
        if ($handle -and !$observed.ContainsKey($handle) -and ($aliases.ContainsKey($handle) -or
                $type -eq [System.Windows.Automation.ControlType]::Window)) {
            $observed[$handle] = @{hwnd=$handle; name=$visible.Current.Name; first_step=$step;
                control_type=$type.ProgrammaticName}
        }
    }
}

function Read-Rect($rect) {
    return @($rect.Left, $rect.Top, $rect.Right, $rect.Bottom)
}

function Add-IdentityCount($counts, $value) {
    if ($value) {
        if ($counts.ContainsKey($value)) { $counts[$value] += 1 }
        else { $counts[$value] = 1 }
    }
}

function New-Selector($entry, $ids, $names) {
    if ($entry.id -and $ids[$entry.id] -eq 1) { return @{id=$entry.id} }
    if ($entry.name -and $names[$entry.name] -eq 1) { return @{name=$entry.name} }
}

function Read-ControlDraft($window, $limit) {
    $rows = New-Object 'System.Collections.Generic.List[object]'
    if ($limit -eq 0) { return @{status='SKIPPED'; scanned=0; controls=@()} }
    $cache = [System.Windows.Automation.CacheRequest]::new()
    $cache.TreeFilter = [System.Windows.Automation.Condition]::TrueCondition
    foreach ($property in @($element::ProcessIdProperty, $element::AutomationIdProperty, $element::NameProperty,
            $element::IsOffscreenProperty, $element::BoundingRectangleProperty, $element::ControlTypeProperty,
            $element::IsEnabledProperty, $element::IsPasswordProperty, $element::NativeWindowHandleProperty)) {
        $cache.Add($property)
    }
    $ids = [System.Collections.Generic.Dictionary[string,int]]::new([StringComparer]::Ordinal)
    $names = [System.Collections.Generic.Dictionary[string,int]]::new([StringComparer]::Ordinal)
    $lineage = [System.Collections.Generic.Stack[object]]::new()
    $windowHandle = $window.Current.NativeWindowHandle
    $node = $walker.GetFirstChild($window, $cache)
    $scanned = 0
    $foreign = 0
    while ($node -and $scanned -lt $limit) {
        $scanned += 1
        $props = $node.Cached
        $sameProcess = $props.ProcessId -eq $ProcessId
        $handle = $props.NativeWindowHandle
        $otherWindow = $handle -and $handle -ne $windowHandle -and
            [CirvenVisibleWindows]::IsTopLevel([IntPtr]$handle)
        if (!$sameProcess) { $foreign += 1 }
        elseif (!$otherWindow) {
            $id = $props.AutomationId
            $name = $props.Name
            Add-IdentityCount $ids $id
            Add-IdentityCount $names $name
            $rect = $props.BoundingRectangle
            if (!$props.IsPassword -and !$props.IsOffscreen -and !$rect.IsEmpty -and ($id -or $name)) {
                $rows.Add([ordered]@{id=$id; name=$name; role=$props.ControlType.ProgrammaticName;
                    enabled=$props.IsEnabled; rectangle=(Read-Rect $rect); selector=$null})
            }
        }
        $child = if ($sameProcess -and !$otherWindow) { $walker.GetFirstChild($node, $cache) } else { $null }
        if ($child) { $lineage.Push($node); $node = $child; continue }
        $sibling = $walker.GetNextSibling($node, $cache)
        while (!$sibling -and $lineage.Count) {
            $sibling = $walker.GetNextSibling($lineage.Pop(), $cache)
        }
        $node = $sibling
    }
    $status = 'OBSERVED'
    if ($node) { $status = 'LIMITED' }
    elseif ($foreign) { $status = 'FOREIGN_SUBTREE' }
    else {
        foreach ($row in $rows) { $row.selector = New-Selector $row $ids $names }
    }
    return @{status=$status; scanned=$scanned; foreign_subtrees=$foreign; controls=$rows.ToArray()}
}

function Get-Discovery {
    $issues = New-Object 'System.Collections.Generic.List[string]'
    $rows = New-Object 'System.Collections.Generic.List[object]'
    $scope = @{pid=$ProcessId; birth=$born.ToString('o'); executable=$exe}
    try {
        $handles = @([CirvenVisibleWindows]::OwnedBy($ProcessId))
        if (!$handles.Count) { $issues.Add('No visible top-level windows in the selected process') }
        if ($handles.Count -gt 48) { $issues.Add('Only the first 48 visible windows were inspected') }
        $ids = [System.Collections.Generic.Dictionary[string,int]]::new([StringComparer]::Ordinal)
        $names = [System.Collections.Generic.Dictionary[string,int]]::new([StringComparer]::Ordinal)
        $identitiesComplete = $handles.Count -le 48
        foreach ($hwnd in ($handles | Select-Object -First 48)) {
            Assert-Process
            $row = [ordered]@{hwnd=$hwnd.ToInt64(); window_class=[CirvenVisibleWindows]::ClassName($hwnd);
                id=$null; name=$null; selector=$null;
                status='UNAVAILABLE'; controls=@()}
            $rows.Add($row)
            try {
                if ([CirvenVisibleWindows]::IsIconic($hwnd)) { $row.status = 'MINIMIZED'; continue }
                $window = $element::FromHandle($hwnd)
                Confirm-Window $window $hwnd.ToInt64()
                $props = $window.Current
                $rect = $props.BoundingRectangle
                $row.id = $props.AutomationId
                $row.name = $props.Name
                $row.role = $props.ControlType.ProgrammaticName
                if (!(Test-Visibility $window)) { $row.status = 'OFFSCREEN'; continue }
                Add-IdentityCount $ids $row.id
                Add-IdentityCount $names $row.name
                $row.viewport = @([int]$rect.Width, [int]$rect.Height)
                $row.rectangle = Read-Rect $rect
                $draft = Read-ControlDraft $window $spec.control_limit
                $row.status = 'OBSERVED'
                $row.controls = $draft.controls
                $row.control_status = $draft.status
                $row.controls_scanned = $draft.scanned
                $row.foreign_subtrees = $draft.foreign_subtrees
                $row.unresolved_controls = @($draft.controls | Where-Object { !$_.selector }).Count
            } catch {
                $identitiesComplete = $false
                $row.issue = $_.Exception.Message
            }
        }
        Assert-Process
        $after = @([CirvenVisibleWindows]::OwnedBy($ProcessId))
        if ($handles.Count -ne $after.Count -or @($handles | Where-Object { $_ -notin $after }).Count) {
            $identitiesComplete = $false
            $issues.Add('The visible window set changed during discovery')
        }
        foreach ($row in $rows) {
            if ($row.status -eq 'OBSERVED' -and $identitiesComplete) {
                $row.selector = New-Selector $row $ids $names
            }
            if (!$row.selector) { $issues.Add("Window $($row.hwnd) ($($row.status)) has no verified unique selector") }
            if ($row.control_status -in @('LIMITED', 'FOREIGN_SUBTREE')) {
                $issues.Add("Window $($row.hwnd) control enumeration: $($row.control_status)")
            }
        }
        $status = if ($issues.Count) { 'PARTIAL' } else { 'OBSERVED' }
        return @{status=$status; process=$scope; issues=$issues.ToArray(); windows=$rows.ToArray();
            visible_window_count=$handles.Count}
    } catch {
        return @{status='BLOCKED'; process=$scope; issues=@($_.Exception.Message); windows=@()}
    }
}

if ($spec.discover) {
    Get-Discovery | ConvertTo-Json -Depth 12 -Compress
    exit
}

function Find-Layout($window, $controls) {
    $frame = $window.Current.BoundingRectangle
    $boxes = @()
    foreach ($target in $controls) {
        $control = Find-Control $window $target
        if (!(Test-Visibility $control)) { throw 'An expected native control is absent or offscreen' }
        $rect = $control.Current.BoundingRectangle
        if (!$frame.Contains($rect)) { throw 'A native control extends outside its window' }
        $point = [System.Windows.Point]::new($rect.X + $rect.Width / 2, $rect.Y + $rect.Height / 2)
        $hit = $element::FromPoint($point)
        $found = $false
        while ($hit -and $hit.Current.ProcessId -eq $ProcessId) {
            if ([System.Windows.Automation.Automation]::Compare($hit, $control)) { $found = $true; break }
            $hit = $walker.GetParent($hit)
        }
        if (!$found) { throw 'A native control center is occluded' }
        foreach ($previous in $boxes) {
            $overlap = [System.Windows.Rect]::Intersect($rect, $previous)
            if (!$overlap.IsEmpty -and $overlap.Width -gt 1 -and $overlap.Height -gt 1) {
                throw 'Native control hit areas overlap'
            }
        }
        $boxes += $rect
    }
    return @{frame=(Read-Rect $frame); controls=@($boxes | ForEach-Object { ,(Read-Rect $_) })}
}

function Invoke-Scenario($case) {
    $strict = $null -ne $case.PSObject.Properties['windows']
    $report = [ordered]@{verified=$false; process=$identity; observations=@(); steps_run=0}
    $observed = @{}
    $bound = @{}
    $aliases = @{}
    $assertions = @{}
    try {
        Assert-Process
        $main = Find-Window $case.window
        $report.hwnd = $main.Current.NativeWindowHandle
        if (!$report.hwnd) { throw 'A top-level native window handle is required' }
        $report.window = $main.Current.Name
        $frame = $main.Current.BoundingRectangle
        $bound['main'] = @{node=$main; hwnd=$report.hwnd}
        $aliases[$report.hwnd] = 'main'
        $report.observed_viewport = @([int]$frame.Width, [int]$frame.Height)
        if ($case.viewport[0] -ne $report.observed_viewport[0] -or $case.viewport[1] -ne $report.observed_viewport[1]) {
            throw 'Native window dimensions differ from the registered profile'
        }
        if ($strict) { Observe-Windows 0 }
        foreach ($step in $case.steps) {
            $report.steps_run += 1
            $alias = if ($step.window) { [string]$step.window } else { 'main' }
            if (!$bound.ContainsKey($alias)) {
                $target = $case.windows.PSObject.Properties[$alias]
                if (!$target) { throw "An unregistered window alias was requested: $alias" }
                $found = Find-Window $target.Value
                $handle = $found.Current.NativeWindowHandle
                if (!$handle -or $aliases.ContainsKey($handle)) {
                    throw "Multiple aliases resolve to the same native window: $alias"
                }
                $bound[$alias] = @{node=$found; hwnd=$handle}
                $aliases[$handle] = $alias
            }
            $window = $bound[$alias].node
            $handle = $bound[$alias].hwnd
            Confirm-Window $window $handle
            if ($strict) { Observe-Windows $report.steps_run }
            if ($step.op -eq 'layout') {
                $report.observations += @{step=$report.steps_run; layout=(Find-Layout $window $step.controls)}
                if (!$assertions.ContainsKey($alias)) { $assertions[$alias] = $report.steps_run }
                continue
            }
            $elapsed = $clock::StartNew()
            $observedValue = $null
            do {
                Confirm-Window $window $handle
                $control = Find-Control $window $step.target
                $visible = Test-Visibility $control
                $ok = $false
                switch ($step.op) {
                    visible { $ok = $visible }
                    hidden  { $ok = !$visible }
                    focused { $ok = $visible -and $control.Current.HasKeyboardFocus }
                    text   {
                        if ($visible) {
                            $observedValue = $control.Current.Name
                            $ok = $observedValue -ceq $step.value
                        }
                    }
                    value   {
                        if ($visible) {
                            $observedValue = $control.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value
                            $ok = $observedValue -ceq $step.value
                        }
                    }
                    focus {
                        if ($visible -and $control.Current.IsEnabled) { $control.SetFocus(); $ok = $true }
                    }
                    invoke {
                        if ($visible -and $control.Current.IsEnabled) {
                            $control.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
                            $ok = $true
                        }
                    }
                    fill {
                        if ($visible -and $control.Current.IsEnabled) {
                            $control.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($step.value)
                            $ok = $true
                        }
                    }
                    default { throw 'Unsupported native step' }
                }
                if (!$ok) { Start-Sleep -Milliseconds 50 }
            } while (!$ok -and $elapsed.ElapsedMilliseconds -lt $TimeoutMs)
            if (!$ok) { throw "Native assertion or action failed at step $($report.steps_run) ($($step.op))" }
            if ($step.op -in @('text', 'value', 'visible', 'focused') -and !$assertions.ContainsKey($alias)) {
                $assertions[$alias] = $report.steps_run
            }
            if ($step.op -in @('text', 'value')) {
                $report.observations += @{step=$report.steps_run; observed=$observedValue}
            }
        }
        Confirm-Window $main $report.hwnd
        if ($strict) {
            Observe-Windows ($report.steps_run + 1)
            foreach ($handle in $observed.Keys) {
                if (!$aliases.ContainsKey($handle)) { throw "An unregistered native window was observed: $($observed[$handle].name)" }
            }
            $required = @('main') + @($case.windows.PSObject.Properties | ForEach-Object { $_.Name })
            foreach ($requiredAlias in $required) {
                if (!$assertions.ContainsKey($requiredAlias)) { throw "Native window has no positive assertion: $requiredAlias" }
            }
        }
        $report.verified = $true
    } catch {
        $report.issue = $_.Exception.Message
        try { Assert-Process } catch {
            $report.target_lost = $true
            $report.issue = 'Target process unavailable or changed during native execution'
        }
    }
    if ($strict) {
        $report.window_coverage = @($observed.Values | Sort-Object first_step, hwnd | ForEach-Object {
            $alias = if ($aliases.ContainsKey($_.hwnd)) { $aliases[$_.hwnd] } else { $null }
            [ordered]@{hwnd=$_.hwnd; name=$_.name; control_type=$_.control_type; first_step=$_.first_step; alias=$alias;
                assertion_step=$(if ($alias -and $assertions.ContainsKey($alias)) { $assertions[$alias] } else { $null })}
        })
    }
    return $report
}

for ($index = 0; $index -lt $cases.Count; $index++) {
    $elapsed = $clock::StartNew()
    $result = Invoke-Scenario $cases[$index]
    $result.elapsed_ms = $elapsed.ElapsedMilliseconds
    [Console]::WriteLine((@{index=$index; result=$result} | ConvertTo-Json -Depth 12 -Compress))
    [Console]::Out.Flush()
    if ($result.target_lost) { break }
}
