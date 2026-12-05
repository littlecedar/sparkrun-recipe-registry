"""Optional Django admin sidecar for autofactory (t8).

Nothing here is imported by the stdlib daemon; the package is usable only when
the ``web`` extra is installed.  The sidecar reads ``factory.db`` through
unmanaged models and mutates it only through ``FactoryAPI`` gate actions.
"""
