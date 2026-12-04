"""CAN buses: a USB-CAN adapter of this computer shared over the network.

A CAN bus is its own kind of object next to the serial mappings: its own part of
config.json (can_buses), its own engine (this package) and its own REST routes
(/api/v1/can). Nothing here is used unless a CAN bus is set up."""
