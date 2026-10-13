function cursor_prompt -d "Set up a simple prompt when running under Cursor agents or the Claude Code desktop terminal"
    # The Claude Code desktop app sets this in its integrated terminal panel
    set -l claude_desktop_term_program claude-desktop

    if set -q CURSOR_TRACE_ID; or set -q CURSOR_AGENT
        function fish_prompt
            echo ''
        end

        function fish_right_prompt
            echo ''
        end

        return 0
    else if test "$TERM_PROGRAM" = $claude_desktop_term_program
        # Empty prompt: the panel already marks each command and its exit
        # status in the left gutter
        function fish_prompt
        end

        function fish_right_prompt
        end

        # A blank line after each command's output separates one command
        # from the next. Fish skips this event for an empty command line.
        function _claude_desktop_separate_commands --on-event fish_postexec
            echo
        end

        return 0
    else
        return 1
    end
end
