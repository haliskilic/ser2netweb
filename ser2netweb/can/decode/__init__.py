"""Protocol decoders over ``ser2netweb.can.frame.Frame``: ISO-TP (ISO 15765-2) and UDS
(ISO 14229), SAE J1939, CANopen (CiA 301), and CAN databases (DBC; ARXML, KCD and SYM
through cantools). They only look at frames; none of them sends anything. Time-outs are
judged by the frames' own time stamps (or the time the caller gives), never by the clock
of this computer."""
