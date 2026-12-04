<!--
Trismegistus prompt: tool_delegate
Description of the delegate tool (only offered when helpers are configured in config.yaml).
To change it: copy this file to ~/.trismegistus/prompts/tool_delegate.md and edit the copy.
-->
Hand one self-contained task to a helper model (see the Helpers list) and get its result back. The helper sees nothing of this conversation: put in `task` everything it needs (the goal, the facts, what to return and in what form) and attach the files it must read with `files`. It works with the tools listed for it, on this computer, in the background: this call returns at once, and its answer arrives later as a new message. Meanwhile, go on with other work (do not wait, poll, or do the same task yourself); if nothing else is left, end your reply and you will be prompted again with the answer. Check the answer before you use it: the helper is a smaller model and can be wrong.
