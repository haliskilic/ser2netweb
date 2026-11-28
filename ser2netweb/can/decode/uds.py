"""UDS (ISO 14229-1) and OBD-II (SAE J1979) messages, over the PDUs of ``isotp``: the
service names, negative response codes, "response pending", and ``UdsTracker`` that pairs
requests with their responses and measures P2 (request end .. first response start) and
P2* (a "response pending" .. the next response)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

SERVICES = {
    0x10: "DiagnosticSessionControl", 0x11: "ECUReset", 0x14: "ClearDiagnosticInformation",
    0x19: "ReadDTCInformation", 0x22: "ReadDataByIdentifier", 0x23: "ReadMemoryByAddress",
    0x24: "ReadScalingDataByIdentifier", 0x27: "SecurityAccess", 0x28: "CommunicationControl",
    0x29: "Authentication", 0x2A: "ReadDataByPeriodicIdentifier",
    0x2C: "DynamicallyDefineDataIdentifier", 0x2E: "WriteDataByIdentifier",
    0x2F: "InputOutputControlByIdentifier", 0x31: "RoutineControl", 0x34: "RequestDownload",
    0x35: "RequestUpload", 0x36: "TransferData", 0x37: "RequestTransferExit",
    0x38: "RequestFileTransfer", 0x3D: "WriteMemoryByAddress", 0x3E: "TesterPresent",
    0x83: "AccessTimingParameter", 0x84: "SecuredDataTransmission", 0x85: "ControlDTCSetting",
    0x86: "ResponseOnEvent", 0x87: "LinkControl",
}
OBD_SERVICES = {
    0x01: "OBD ShowCurrentData", 0x02: "OBD ShowFreezeFrameData", 0x03: "OBD ShowStoredDTCs",
    0x04: "OBD ClearDTCs", 0x05: "OBD OxygenSensorMonitoring", 0x06: "OBD OnBoardMonitoring",
    0x07: "OBD ShowPendingDTCs", 0x08: "OBD ControlOnBoardSystem", 0x09: "OBD VehicleInformation",
    0x0A: "OBD PermanentDTCs",
}
NRC = {
    0x10: "generalReject", 0x11: "serviceNotSupported", 0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat", 0x14: "responseTooLong",
    0x21: "busyRepeatRequest", 0x22: "conditionsNotCorrect", 0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent", 0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange", 0x33: "securityAccessDenied", 0x34: "authenticationRequired",
    0x35: "invalidKey", 0x36: "exceededNumberOfAttempts", 0x37: "requiredTimeDelayNotExpired",
    0x38: "secureDataTransmissionRequired", 0x39: "secureDataTransmissionNotAllowed",
    0x3A: "secureDataVerificationFailed",
    0x50: "certificateVerificationFailedInvalidTimePeriod",
    0x51: "certificateVerificationFailedInvalidSignature",
    0x52: "certificateVerificationFailedInvalidChainOfTrust",
    0x53: "certificateVerificationFailedInvalidType",
    0x54: "certificateVerificationFailedInvalidFormat",
    0x55: "certificateVerificationFailedInvalidContent",
    0x56: "certificateVerificationFailedInvalidScope",
    0x57: "certificateVerificationFailedInvalidCertificate", 0x58: "ownershipVerificationFailed",
    0x59: "challengeCalculationFailed", 0x5A: "settingAccessRightsFailed",
    0x5B: "sessionKeyCreationDerivationFailed", 0x5C: "configurationDataUsageFailed",
    0x5D: "deAuthenticationFailed",
    0x70: "uploadDownloadNotAccepted", 0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure", 0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession", 0x7F: "serviceNotSupportedInActiveSession",
    0x81: "rpmTooHigh", 0x82: "rpmTooLow", 0x83: "engineIsRunning", 0x84: "engineIsNotRunning",
    0x85: "engineRunTimeTooLow", 0x86: "temperatureTooHigh", 0x87: "temperatureTooLow",
    0x88: "vehicleSpeedTooHigh", 0x89: "vehicleSpeedTooLow", 0x8A: "throttlePedalTooHigh",
    0x8B: "throttlePedalTooLow", 0x8C: "transmissionRangeNotInNeutral",
    0x8D: "transmissionRangeNotInGear", 0x8F: "brakeSwitchesNotClosed",
    0x90: "shifterLeverNotInPark", 0x91: "torqueConverterClutchLocked", 0x92: "voltageTooHigh",
    0x93: "voltageTooLow", 0x94: "resourceTemporarilyNotAvailable",
}
NRC_PENDING = 0x78
NEGATIVE = 0x7F
# services whose second byte is a sub-function (bit 7: suppress the positive response)
SUBFUNCTION = frozenset({0x10, 0x11, 0x19, 0x27, 0x28, 0x29, 0x2C, 0x31, 0x3E, 0x83, 0x85,
                         0x86, 0x87})
# services whose request carries a 16-bit data identifier (0x31: the routine identifier,
# after the sub-function)
IDENTIFIER = frozenset({0x22, 0x24, 0x2E, 0x2F})
SESSIONS = {1: "defaultSession", 2: "programmingSession", 3: "extendedDiagnosticSession",
            4: "safetySystemDiagnosticSession"}
RESETS = {1: "hardReset", 2: "keyOffOnReset", 3: "softReset", 4: "enableRapidPowerShutDown",
          5: "disableRapidPowerShutDown"}
ROUTINE_CONTROL = {1: "startRoutine", 2: "stopRoutine", 3: "requestRoutineResults"}


def service_name(sid: int) -> str:
    """The name of a request service id (also of OBD modes)."""
    return SERVICES.get(sid) or OBD_SERVICES.get(sid) or f"service 0x{sid:02X}"


def nrc_name(code: int) -> str:
    if code in NRC:
        return NRC[code]
    if 0x38 <= code <= 0x4F:
        return "reservedByExtendedDataLinkSecurityDocument"
    if 0x95 <= code <= 0xEF:
        return "reservedForSpecificConditionsNotCorrect"
    if 0xF0 <= code <= 0xFE:
        return "vehicleManufacturerSpecificConditionsNotCorrect"
    return f"NRC 0x{code:02X}"


@dataclass
class UdsMessage:
    kind: str                # "request" | "response" | "negative" | "empty"
    sid: int                 # the service (of a request; also of the response / the rejected request)
    service: str
    sub: int | None = None   # the sub-function, without the suppress bit
    suppress: bool = False   # suppressPosRspMsgIndicationBit (requests)
    did: int | None = None   # data / routine identifier, where the service has one
    nrc: int | None = None
    nrc_name: str = ""
    data: bytes = b""        # what follows (sid, sub-function, identifier)

    @property
    def pending(self) -> bool:
        return self.kind == "negative" and self.nrc == NRC_PENDING

    @property
    def summary(self) -> str:
        if self.kind == "empty":
            return "empty"
        text = self.service + (" response" if self.kind == "response" else "")
        if self.kind == "negative":
            return f"{self.service} negative response: {self.nrc_name}"
        if self.sub is not None:
            names = {0x10: SESSIONS, 0x11: RESETS, 0x31: ROUTINE_CONTROL}.get(self.sid, {})
            text += f" {names.get(self.sub, f'0x{self.sub:02X}')}"
        if self.did is not None:
            text += f" 0x{self.did:04X}"
        if self.suppress:
            text += " (no positive response wanted)"
        return text


def parse(payload: bytes) -> UdsMessage:
    """What a UDS / OBD payload is (one ISO-TP PDU)."""
    if not payload:
        return UdsMessage("empty", 0, "")
    b0 = payload[0]
    if b0 == NEGATIVE:
        sid = payload[1] if len(payload) > 1 else 0
        code = payload[2] if len(payload) > 2 else 0
        return UdsMessage("negative", sid, service_name(sid), nrc=code, nrc_name=nrc_name(code),
                          data=bytes(payload[3:]))
    response = 0x40 <= b0 < 0x80 or b0 >= 0xC0
    sid = b0 - 0x40 if response else b0
    msg = UdsMessage("response" if response else "request", sid, service_name(sid))
    rest = payload[1:]
    if sid in SUBFUNCTION and rest:
        msg.sub = rest[0] & 0x7F
        msg.suppress = bool(rest[0] & 0x80) and not response
        rest = rest[1:]
        if sid == 0x31 and len(rest) >= 2:
            msg.did, rest = int.from_bytes(rest[:2], "big"), rest[2:]
    elif sid in IDENTIFIER and len(rest) >= 2:
        msg.did, rest = int.from_bytes(rest[:2], "big"), rest[2:]
    msg.data = bytes(rest)
    return msg


def is_response_to(request: UdsMessage, response: UdsMessage) -> bool:
    return response.kind in ("response", "negative") and response.sid == request.sid


@dataclass
class Exchange:
    request: UdsMessage
    request_id: int              # the identifier the request came on
    start_ns: int                # the request's first frame
    end_ns: int                  # the request's last frame
    responses: list[tuple[UdsMessage, int, int, int]] = field(default_factory=list)
    #                             (message, identifier, start ns, end ns)
    p2_ns: int | None = None     # request end .. first response start
    p2_star_ns: list[int] = field(default_factory=list)   # each "pending" .. the next response
    p2_exceeded: bool = False
    p2_star_exceeded: bool = False
    complete: bool = False       # a final response came (or none was wanted)
    timed_out: bool = False      # no (final) response in time
    superseded: bool = False     # a new request came first
    functional: bool = False


class UdsTracker:
    """Pairs UDS requests with their responses. `p2_ms` / `p2_star_ms`: the server's
    P2 / P2* limits (ISO 14229-2 defaults 50 ms / 5000 ms), which only mark an exchange;
    it ends as timed out when no final response came within `timeout_ms` (default: P2*)
    after the request or its last response. `functional_ids`: request identifiers that
    address several servers (their exchanges take responses from any identifier and end
    P2* after the last one)."""

    def __init__(self, *, p2_ms: int = 50, p2_star_ms: int = 5000, timeout_ms: int | None = None,
                 functional_ids: Iterable[int] = (0x7DF,)) -> None:
        self.p2 = p2_ms * 1_000_000
        self.p2_star = p2_star_ms * 1_000_000
        self.timeout = (timeout_ms if timeout_ms is not None else p2_star_ms) * 1_000_000
        self.functional = set(functional_ids)
        self._open: dict[int, tuple[Exchange, int | None]] = {}   # request id -> (exchange, reply id)

    def feed(self, pdu: Any) -> list[Exchange]:
        """Take one ISO-TP PDU (isotp.Pdu, or anything with can_id, reply_id, data,
        start_ns, end_ns, complete); returns the exchanges that ended."""
        out = self.expire(pdu.start_ns)
        if not getattr(pdu, "complete", True):
            return out
        msg = parse(pdu.data)
        if msg.kind == "request":
            old = self._open.pop(pdu.can_id, None)
            if old is not None:
                old[0].superseded = True
                out.append(old[0])
            functional = pdu.can_id in self.functional or pdu.reply_id is None
            ex = Exchange(msg, pdu.can_id, pdu.start_ns, pdu.end_ns, functional=functional)
            self._open[pdu.can_id] = (ex, pdu.reply_id)
            return out
        if msg.kind not in ("response", "negative"):
            return out
        key = next((k for k, (ex, reply) in self._open.items()
                    if reply == pdu.can_id and is_response_to(ex.request, msg)), None)
        if key is None:
            key = next((k for k, (ex, _r) in self._open.items()
                        if ex.functional and is_response_to(ex.request, msg)), None)
        if key is None:
            return out
        ex = self._open[key][0]
        last = ex.responses[-1] if ex.responses else None
        ex.responses.append((msg, pdu.can_id, pdu.start_ns, pdu.end_ns))
        if last is None:
            ex.p2_ns = pdu.start_ns - ex.end_ns
            ex.p2_exceeded = ex.p2_ns > self.p2
        elif last[0].pending:
            gap = pdu.start_ns - last[3]
            ex.p2_star_ns.append(gap)
            ex.p2_star_exceeded = ex.p2_star_exceeded or gap > self.p2_star
        if not msg.pending and not ex.functional:
            ex.complete = True
            del self._open[key]
            out.append(ex)
        return out

    def expire(self, now_ns: int) -> list[Exchange]:
        out = []
        for key, (ex, _reply) in list(self._open.items()):
            last = ex.responses[-1][3] if ex.responses else ex.end_ns
            pending = bool(ex.responses) and ex.responses[-1][0].pending
            if ex.request.suppress and not ex.responses and now_ns - ex.end_ns > self.p2:
                ex.complete = True               # no positive response wanted, none came
            elif ex.functional and ex.responses and not pending and now_ns - last > self.p2_star:
                ex.complete = True
            elif now_ns - last > self.timeout and (pending or not ex.functional or not ex.responses):
                ex.timed_out = True
            else:
                continue
            del self._open[key]
            out.append(ex)
        return out
