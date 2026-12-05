on run
    set homePath to POSIX path of (path to home folder)
    set uvPath to "/opt/homebrew/bin/uv"
    set scriptPath to homePath & "src/apod-backgrounds/apod_backgrounds.py"
    set outputRoot to homePath & "Pictures/APOD"
    set logPath to homePath & "Library/Logs/apod_backgrounds.log"

    try
        my appendLog(logPath, "Starting APOD update.")
        with timeout of 600 seconds
            my updateBackgrounds(uvPath, scriptPath, outputRoot, logPath)
        end timeout
        my appendLog(logPath, "APOD script finished.")
    on error errorText number errorNumber
        my appendLog(logPath, "ERROR (" & errorNumber & ") " & errorText)
    end try
end run

on updateBackgrounds(uvPath, scriptPath, outputRoot, logPath)
    do shell script "/bin/test -x " & quoted form of uvPath
    do shell script "/bin/test -r " & quoted form of scriptPath
    -- Include Homebrew so Python can find the optional video tools.
    set shellCommand to "PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin " & ¬
        quoted form of uvPath & " run " & quoted form of scriptPath & ¬
        " --output " & quoted form of outputRoot & " --set-wallpaper --update-zoom" & ¬
        " >>" & quoted form of logPath & " 2>&1"
    do shell script shellCommand
end updateBackgrounds

on appendLog(logPath, messageText)
    set timestamp to do shell script "/bin/date '+%Y-%m-%d %H:%M:%S %z'"
    do shell script "/usr/bin/printf '%s\\n' " & ¬
        quoted form of (timestamp & " " & messageText) & " >>" & quoted form of logPath
end appendLog
