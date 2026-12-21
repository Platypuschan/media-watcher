"""Pure, database-free website adapters."""
def get_provider(name, settings=None):
    if name == "aw":
        from .aw import AWProvider
        return AWProvider(settings)
    if name == "bs":
        from .bs import BSProvider
        return BSProvider(settings)
    raise ValueError(f"unknown provider: {name}")
