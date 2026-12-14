    def run(recent, prefix):
        # Suggests completions from recent searches (not a model).
return [s for s in recent if s.startswith(prefix)]
