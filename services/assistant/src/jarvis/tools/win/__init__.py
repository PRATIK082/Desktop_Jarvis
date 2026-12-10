"""Windows action layer: one module per family of things a person does on a PC.

Every module here exposes plain ``Tool`` subclasses plus a ``register(registry)``
function. ``jarvis.tools.registry.build_default_registry`` calls those functions
at the end of registration, so adding a capability never means editing the
2757-line registry file.
"""
