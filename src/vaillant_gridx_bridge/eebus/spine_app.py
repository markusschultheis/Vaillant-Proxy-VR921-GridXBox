from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from ..model import HeatPumpState, utc_now
from ..recorder import EventRecorder
from .addressing import SpineAddress
from .builders import MessageCounter, build_reply_datagram, build_result_ok
from .datagram import CmdClassifier, SpineDatagram


DEVICE_INFORMATION_ENTITY = (0,)
CEM_MONITOR_ENTITY = (1,)
CEM_VISUALIZATION_ENTITY = (2,)
HEATPUMP_ENTITY = (3,)
COMPRESSOR_ENTITY = (3, 1)
DHW_ENTITY = (4,)
HEATING_CIRCUIT_ENTITY = (5,)
HEATING_ZONE_ENTITY = (5, 1)
HVAC_ROOM_ENTITY = (5, 1, 1)
TEMPERATURE_SENSOR_ENTITY = (6,)

DEVICE_CLASSIFICATION_FEATURE = 4
HVAC_FEATURE = 9
MEASUREMENT_FEATURE = 11
SETPOINT_FEATURE = 18
ELECTRICAL_FEATURE = 7
SMART_ENERGY_MANAGEMENT_FEATURE = 19
MEASUREMENT_ID_POWER_TOTAL = 9


def _scaled(value: float, scale: int = -1) -> dict[str, int]:
    factor = 10 ** (-scale)
    return {"number": int(round(value * factor)), "scale": scale}


def _scaled_w(value: float) -> dict[str, int]:
    return _scaled(value, -1)


@dataclass(frozen=True, slots=True)
class Subscription:
    client: SpineAddress
    server: SpineAddress
    server_feature_type: str | None = None


class HeatPumpSpineApplication:
    """Field-aligned Vaillant VR921 heat-pump application surface.

    v0.1.21 keeps the proven v0.1.20 parent/child MPC topology unchanged and changes only the
    MeasurementData value semantics. Power samples now carry the SPINE MeasurementData key
    ``valueType=value`` plus an absolute observation timestamp, ``valueSource=measuredValue`` and
    ``valueState=normal`` on both HeatPumpAppliance 3/11 and Compressor 3.1/11.

    The bridge remains a telemetry qualification endpoint: application writes and non-NodeManagement
    calls are rejected fail-closed and are never forwarded to the physical heat pump.
    """

    def __init__(
        self,
        *,
        local_device_address: str,
        recorder: EventRecorder,
        manufacturer: str = "Vaillant",
        model: str = "VR921",
        appliance_model: str = "aroTHERM plus",
        phase: str = "a",
    ) -> None:
        self.local_device_address = local_device_address
        self.recorder = recorder
        self.manufacturer = manufacturer
        self.model = model
        self.appliance_model = appliance_model
        self.phase = phase
        self._state = HeatPumpState(power_w=None, observed_at=utc_now(), source="startup")
        self._state_version = 0
        self._notification_version = 0
        self._subscriptions: list[Subscription] = []
        self._pending_initial_notifications: set[Subscription] = set()
        self._armed_hvac_initial_notifications: set[Subscription] = set()

    @property
    def state_version(self) -> int:
        return self._state_version

    @property
    def notification_version(self) -> int:
        """Version used by SHIP loops to flush state and newly-created subscription notifications."""
        return self._notification_version

    @property
    def state(self) -> HeatPumpState:
        return self._state

    def update_state(self, state: HeatPumpState) -> None:
        self._state = state
        self._state_version += 1
        self._notification_version += 1
        self.recorder.write("source_state", state.to_dict())

    @property
    def subscriptions(self) -> tuple[Subscription, ...]:
        return tuple(self._subscriptions)

    @staticmethod
    def _feature_type_for_address(address: SpineAddress) -> str | None:
        key = (tuple(address.entity or ()), address.feature)
        return {
            (DEVICE_INFORMATION_ENTITY, 0): "NodeManagement",
            (DEVICE_INFORMATION_ENTITY, 1): "DeviceClassification",
            (CEM_MONITOR_ENTITY, DEVICE_CLASSIFICATION_FEATURE): "DeviceClassification",
            (CEM_VISUALIZATION_ENTITY, DEVICE_CLASSIFICATION_FEATURE): "DeviceClassification",
            (HEATPUMP_ENTITY, DEVICE_CLASSIFICATION_FEATURE): "DeviceClassification",
            (HEATPUMP_ENTITY, ELECTRICAL_FEATURE): "ElectricalConnection",
            (HEATPUMP_ENTITY, MEASUREMENT_FEATURE): "Measurement",
            (COMPRESSOR_ENTITY, ELECTRICAL_FEATURE): "ElectricalConnection",
            (COMPRESSOR_ENTITY, MEASUREMENT_FEATURE): "Measurement",
            (COMPRESSOR_ENTITY, SMART_ENERGY_MANAGEMENT_FEATURE): "SmartEnergyManagementPs",
            (DHW_ENTITY, HVAC_FEATURE): "HVAC",
            (DHW_ENTITY, MEASUREMENT_FEATURE): "Measurement",
            (DHW_ENTITY, SETPOINT_FEATURE): "Setpoint",
            (HEATING_CIRCUIT_ENTITY, DEVICE_CLASSIFICATION_FEATURE): "DeviceClassification",
            (HEATING_ZONE_ENTITY, DEVICE_CLASSIFICATION_FEATURE): "DeviceClassification",
            (HVAC_ROOM_ENTITY, DEVICE_CLASSIFICATION_FEATURE): "DeviceClassification",
            (HVAC_ROOM_ENTITY, HVAC_FEATURE): "HVAC",
            (HVAC_ROOM_ENTITY, MEASUREMENT_FEATURE): "Measurement",
            (HVAC_ROOM_ENTITY, SETPOINT_FEATURE): "Setpoint",
            (TEMPERATURE_SENSOR_ENTITY, MEASUREMENT_FEATURE): "Measurement",
        }.get(key)

    def destination_list(self) -> dict[str, Any]:
        return {
            "nodeManagementDestinationData": [
                {
                    "deviceDescription": {
                        "deviceAddress": {"device": self.local_device_address},
                        "deviceType": "Generic",
                        "networkFeatureSet": "gateway",
                    }
                }
            ]
        }

    def subscription_data(self) -> dict[str, Any]:
        return {
            "subscriptionEntry": [
                {
                    "clientAddress": subscription.client.to_mapping(),
                    "serverAddress": subscription.server.to_mapping(),
                }
                for subscription in self._subscriptions
            ]
        }

    @staticmethod
    def _fn(function: str, *, read: bool = False, write: bool = False) -> dict[str, Any]:
        possible: dict[str, Any] = {}
        if read:
            possible["read"] = {}
        if write:
            possible["write"] = {}
        return {"function": function, "possibleOperations": possible}

    def detailed_discovery(self) -> dict[str, Any]:
        node_management_functions = [
            self._fn("nodeManagementDetailedDiscoveryData", read=True),
            self._fn("nodeManagementUseCaseData", read=True),
            self._fn("nodeManagementSubscriptionRequestCall"),
            self._fn("nodeManagementSubscriptionDeleteCall"),
            self._fn("nodeManagementSubscriptionData", read=True),
            self._fn("nodeManagementDestinationListData", read=True),
        ]
        classification_manufacturer_functions = [
            self._fn("deviceClassificationManufacturerData", read=True),
            self._fn("deviceClassificationUserData", read=True),
        ]
        classification_user_functions = [self._fn("deviceClassificationUserData", read=True)]
        measurement_functions = [
            self._fn("measurementConstraintsListData", read=True),
            self._fn("measurementDescriptionListData", read=True),
            self._fn("measurementListData", read=True),
        ]
        electrical_functions = [
            self._fn("electricalConnectionDescriptionListData", read=True),
            self._fn("electricalConnectionParameterDescriptionListData", read=True),
        ]
        sem_functions = [self._fn("smartEnergyManagementPsData", read=True, write=True)]
        dhw_hvac_functions = [
            self._fn("hvacOperationModeDescriptionListData", read=True),
            self._fn("hvacOverrunDescriptionListData", read=True),
            self._fn("hvacOverrunListData", read=True, write=True),
            self._fn("hvacSystemFunctionDescriptionListData", read=True),
            self._fn("hvacSystemFunctionListData", read=True, write=True),
            self._fn("hvacSystemFunctionOperationModeRelationListData", read=True),
            self._fn("hvacSystemFunctionSetpointRelationListData", read=True),
        ]
        room_hvac_functions = [
            self._fn("hvacOperationModeDescriptionListData", read=True),
            self._fn("hvacSystemFunctionDescriptionListData", read=True),
            self._fn("hvacSystemFunctionListData", read=True, write=True),
            self._fn("hvacSystemFunctionOperationModeRelationListData", read=True),
            self._fn("hvacSystemFunctionSetpointRelationListData", read=True),
        ]
        setpoint_functions = [
            self._fn("setpointConstraintsListData", read=True),
            self._fn("setpointDescriptionListData", read=True),
            self._fn("setpointListData", read=True, write=True),
        ]

        entities = [
            (DEVICE_INFORMATION_ENTITY, "DeviceInformation"),
            (CEM_MONITOR_ENTITY, "CEM"),
            (CEM_VISUALIZATION_ENTITY, "CEM"),
            (HEATPUMP_ENTITY, "HeatPumpAppliance"),
            (COMPRESSOR_ENTITY, "Compressor"),
            (DHW_ENTITY, "DHWCircuit"),
            (HEATING_CIRCUIT_ENTITY, "HeatingCircuit"),
            (HEATING_ZONE_ENTITY, "HeatingZone"),
            (HVAC_ROOM_ENTITY, "HVACRoom"),
            (TEMPERATURE_SENSOR_ENTITY, "TemperatureSensor"),
        ]

        features: list[tuple[tuple[int, ...], int, str, str, list[dict[str, Any]]]] = [
            (DEVICE_INFORMATION_ENTITY, 0, "NodeManagement", "special", node_management_functions),
            (DEVICE_INFORMATION_ENTITY, 1, "DeviceClassification", "server", classification_manufacturer_functions),
            (CEM_MONITOR_ENTITY, DEVICE_CLASSIFICATION_FEATURE, "DeviceClassification", "server", classification_user_functions),
            (CEM_VISUALIZATION_ENTITY, DEVICE_CLASSIFICATION_FEATURE, "DeviceClassification", "server", classification_user_functions),
            (HEATPUMP_ENTITY, DEVICE_CLASSIFICATION_FEATURE, "DeviceClassification", "server", classification_manufacturer_functions),
            # v0.1.21 compatibility mirror retained from v0.1.20: gridX may resolve the parent MonitoredUnit MPC
            # use case locally on HeatPumpAppliance instead of traversing to Compressor 3.1.
            (HEATPUMP_ENTITY, ELECTRICAL_FEATURE, "ElectricalConnection", "server", electrical_functions),
            (HEATPUMP_ENTITY, MEASUREMENT_FEATURE, "Measurement", "server", measurement_functions),
            (COMPRESSOR_ENTITY, ELECTRICAL_FEATURE, "ElectricalConnection", "server", electrical_functions),
            (COMPRESSOR_ENTITY, MEASUREMENT_FEATURE, "Measurement", "server", measurement_functions),
            (COMPRESSOR_ENTITY, SMART_ENERGY_MANAGEMENT_FEATURE, "SmartEnergyManagementPs", "server", sem_functions),
            (DHW_ENTITY, HVAC_FEATURE, "HVAC", "server", dhw_hvac_functions),
            (DHW_ENTITY, MEASUREMENT_FEATURE, "Measurement", "server", measurement_functions),
            (DHW_ENTITY, SETPOINT_FEATURE, "Setpoint", "server", setpoint_functions),
            (HEATING_CIRCUIT_ENTITY, DEVICE_CLASSIFICATION_FEATURE, "DeviceClassification", "server", classification_user_functions),
            (HEATING_ZONE_ENTITY, DEVICE_CLASSIFICATION_FEATURE, "DeviceClassification", "server", classification_user_functions),
            (HVAC_ROOM_ENTITY, DEVICE_CLASSIFICATION_FEATURE, "DeviceClassification", "server", classification_user_functions),
            (HVAC_ROOM_ENTITY, HVAC_FEATURE, "HVAC", "server", room_hvac_functions),
            (HVAC_ROOM_ENTITY, MEASUREMENT_FEATURE, "Measurement", "server", measurement_functions),
            (HVAC_ROOM_ENTITY, SETPOINT_FEATURE, "Setpoint", "server", setpoint_functions),
            (TEMPERATURE_SENSOR_ENTITY, MEASUREMENT_FEATURE, "Measurement", "server", measurement_functions),
        ]

        return {
            "specificationVersionList": {"specificationVersion": ["1.3.0"]},
            "deviceInformation": {
                "description": {
                    "deviceAddress": {"device": self.local_device_address},
                    "deviceType": "Generic",
                    "networkFeatureSet": "gateway",
                    "lastStateChange": "added",
                }
            },
            "entityInformation": [
                {"description": {"entityAddress": {"entity": list(entity)}, "entityType": entity_type}}
                for entity, entity_type in entities
            ],
            "featureInformation": [
                {
                    "description": {
                        "featureAddress": {"entity": list(entity), "feature": feature_id},
                        "featureType": feature_type,
                        "role": role,
                        "supportedFunction": functions,
                    }
                }
                for entity, feature_id, feature_type, role, functions in features
            ],
        }

    def use_cases(self) -> dict[str, Any]:
        def one(
            entity: tuple[int, ...],
            actor: str,
            name: str,
            scenarios: list[int],
            sub_revision: str = "release",
        ) -> dict[str, Any]:
            return {
                "address": {"device": self.local_device_address, "entity": list(entity)},
                "actor": actor,
                "useCaseSupport": [
                    {
                        "useCaseName": name,
                        "useCaseVersion": "1.0.0",
                        "useCaseAvailable": True,
                        "scenarioSupport": scenarios,
                        "useCaseDocumentSubRevision": sub_revision,
                    }
                ],
            }

        # Single-zone subset matching the user's physical VR921 entity tree.  The ordering follows
        # the public Vaillant VRC720 capture for the shared entities and deliberately omits the
        # second heating zone that is not present in this installation.
        return {
            "useCaseInformation": [
                one(HEATPUMP_ENTITY, "ControllableSystem", "limitationOfPowerConsumption", [1, 2, 3, 4]),
                one(HEATPUMP_ENTITY, "IdentifiableNode", "nodeIdentification", [1]),
                one(HEATPUMP_ENTITY, "MonitoredUnit", "monitoringOfPowerConsumption", [1, 2, 3, 4, 5]),
                one(COMPRESSOR_ENTITY, "Compressor", "optimizationOfSelfConsumptionByHeatPumpCompressorFlexibility", [1, 2], "RC2"),
                one(COMPRESSOR_ENTITY, "MonitoredUnit", "monitoringOfPowerConsumption", [1]),
                one(DHW_ENTITY, "DHW", "monitoringOfDhwTemperature", [1], "RC1"),
                one(DHW_ENTITY, "DHW", "configurationOfDhwTemperature", [1], "RC1-public"),
                one(DHW_ENTITY, "DHW", "configurationOfDhwSystemFunction", [1, 2, 3], "RC1-public"),
                one(DHW_ENTITY, "DHW", "monitoringOfDhwSystemFunction", [1, 2], "RC1-public"),
                one(HVAC_ROOM_ENTITY, "HVACRoom", "configurationOfRoomHeatingTemperature", [1], "RC1"),
                one(HVAC_ROOM_ENTITY, "HVACRoom", "configurationOfRoomHeatingSystemFunction", [1], "RC1"),
                one(HVAC_ROOM_ENTITY, "HVACRoom", "monitoringOfRoomHeatingSystemFunction", [1], "RC1-public"),
                one(HVAC_ROOM_ENTITY, "HVACRoom", "visualizationOfHeatingAreaName", [3]),
                one(HVAC_ROOM_ENTITY, "HVACRoom", "monitoringOfRoomTemperature", [1], "RC1"),
                one(HVAC_ROOM_ENTITY, "HeatingCircuit", "visualizationOfHeatingAreaName", [1]),
                one(HVAC_ROOM_ENTITY, "HeatingZone", "visualizationOfHeatingAreaName", [2]),
                one(TEMPERATURE_SENSOR_ENTITY, "OutdoorTemperatureSensor", "monitoringOfOutdoorTemperature", [1]),
            ]
        }

    def manufacturer_data(self) -> dict[str, Any]:
        return {
            "deviceName": self.appliance_model,
            "deviceCode": "vr921-compatible",
            "brandName": self.manufacturer,
            "powerSource": "mains",
            "serialNumber": self.local_device_address,
        }

    @staticmethod
    def _entity_from_request(request: SpineDatagram) -> tuple[int, ...]:
        return tuple(request.header.destination.entity or ())

    def classification_user_data(self, entity: tuple[int, ...]) -> dict[str, Any]:
        labels = {
            CEM_MONITOR_ENTITY: "CEM",
            CEM_VISUALIZATION_ENTITY: "CEM",
            HEATPUMP_ENTITY: self.appliance_model,
            HEATING_CIRCUIT_ENTITY: "Heizkreis",
            HEATING_ZONE_ENTITY: "Heizkreis",
            HVAC_ROOM_ENTITY: "Heizkreis",
        }
        return {"userLabel": labels.get(entity, self.appliance_model)}

    def measurement_description(self, entity: tuple[int, ...] = COMPRESSOR_ENTITY) -> dict[str, Any]:
        if entity in (HEATPUMP_ENTITY, COMPRESSOR_ENTITY):
            data = [{
                "measurementId": MEASUREMENT_ID_POWER_TOTAL,
                "measurementType": "power",
                "commodityType": "electricity",
                "unit": "W",
                "scopeType": "acPowerTotal",
            }]
        elif entity == DHW_ENTITY:
            data = [{
                "measurementId": 0,
                "measurementType": "temperature",
                "unit": "degC",
                "scopeType": "dhwTemperature",
            }]
        elif entity == HVAC_ROOM_ENTITY:
            data = [{
                "measurementId": 0,
                "measurementType": "temperature",
                "unit": "degC",
                "scopeType": "roomAirTemperature",
            }]
        elif entity == TEMPERATURE_SENSOR_ENTITY:
            data = [{
                "measurementId": 0,
                "measurementType": "temperature",
                "unit": "degC",
                "scopeType": "outsideAirTemperature",
            }]
        else:
            data = []
        return {"measurementDescriptionData": data}

    @staticmethod
    def measurement_constraints(entity: tuple[int, ...] = COMPRESSOR_ENTITY) -> dict[str, Any]:
        # The physical VR921 advertises measurementConstraintsListData on all observed Measurement
        # features. Empty constraints are valid and avoid inventing limits that were not captured.
        return {"measurementConstraintsData": []}

    @staticmethod
    def _spine_timestamp(value: datetime) -> str:
        """Return an absolute SPINE timestamp from a timezone-aware datetime.

        ``AbsoluteOrRelativeTimeType`` is represented as a string by the reference SPINE model.
        Use an RFC3339/ISO-8601 UTC timestamp and keep millisecond precision so read replies and
        subscription notifications are stable and easy to correlate with source observations.
        """
        return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _power_measurement_item(self) -> dict[str, Any] | None:
        if self._state.power_w is None:
            return None
        return {
            "measurementId": MEASUREMENT_ID_POWER_TOTAL,
            "valueType": "value",
            "timestamp": self._spine_timestamp(self._state.observed_at),
            "value": _scaled_w(self._state.power_w),
            "valueSource": "measuredValue",
            "valueState": "normal",
        }

    def measurement_list(self, entity: tuple[int, ...] = COMPRESSOR_ENTITY) -> dict[str, Any]:
        if entity in (HEATPUMP_ENTITY, COMPRESSOR_ENTITY):
            item = self._power_measurement_item()
            return {"measurementData": [item] if item is not None else []}
        if entity == DHW_ENTITY and self._state.dhw_temperature_c is not None:
            return {"measurementData": [{"measurementId": 0, "value": _scaled(self._state.dhw_temperature_c, -1)}]}
        return {"measurementData": []}

    def _record_measurement_value_semantics(
        self,
        *,
        entity: tuple[int, ...],
        payload: Mapping[str, Any],
        delivery: str,
    ) -> None:
        data = payload.get("measurementData")
        if entity not in (HEATPUMP_ENTITY, COMPRESSOR_ENTITY) or not isinstance(data, list) or not data:
            return
        item = data[0]
        if not isinstance(item, Mapping):
            return
        self.recorder.write(
            "measurement_value_semantics",
            {
                "delivery": delivery,
                "entity": list(entity),
                "feature": MEASUREMENT_FEATURE,
                "measurement": dict(item),
            },
        )

    def electrical_connection_description(self) -> dict[str, Any]:
        return {
            "electricalConnectionDescriptionData": [
                {"electricalConnectionId": 0, "powerSupplyType": "ac", "positiveEnergyDirection": "consume"}
            ]
        }

    def electrical_description(self) -> dict[str, Any]:
        return {
            "electricalConnectionParameterDescriptionData": [
                {
                    "electricalConnectionId": 0,
                    "measurementId": MEASUREMENT_ID_POWER_TOTAL,
                    "parameterId": MEASUREMENT_ID_POWER_TOTAL,
                    "acMeasuredPhases": self.phase,
                    "acMeasuredInReferenceTo": "neutral",
                    "acMeasurementType": "real",
                    "acMeasurementVariant": "rms",
                    "voltageType": "ac",
                }
            ]
        }

    def smart_energy_management_ps_data(self) -> dict[str, Any]:
        return {
            "nodeScheduleInformation": {
                "nodeRemoteControllable": True,
                "supportsSingleSlotSchedulingOnly": True,
                "alternativesCount": 0,
                "totalSequencesCountMax": 1,
                "supportsReselection": False,
            }
        }

    @staticmethod
    def hvac_operation_modes() -> dict[str, Any]:
        return {
            "hvacOperationModeDescriptionData": [
                {"operationModeId": 0, "operationModeType": "auto"},
                {"operationModeId": 1, "operationModeType": "on"},
                {"operationModeId": 2, "operationModeType": "off"},
            ]
        }

    @staticmethod
    def hvac_system_function_description(entity: tuple[int, ...]) -> dict[str, Any]:
        function_type = "dhw" if entity == DHW_ENTITY else "heating"
        return {"hvacSystemFunctionDescriptionData": [{"systemFunctionId": 0, "systemFunctionType": function_type}]}

    @staticmethod
    def hvac_system_function_list(entity: tuple[int, ...]) -> dict[str, Any]:
        # Field fidelity: the physical HVACRoom payload contains systemFunctionId,
        # currentOperationModeId and isOperationModeChangeable. isOverrunActive belongs to the
        # DHW system-function surface and is therefore emitted only for the DHWCircuit entity.
        item: dict[str, Any] = {
            "systemFunctionId": 0,
            "currentOperationModeId": 0 if entity == DHW_ENTITY else 2,
            "isOperationModeChangeable": True,
        }
        if entity == DHW_ENTITY:
            item["isOverrunActive"] = False
        return {"hvacSystemFunctionData": [item]}

    @staticmethod
    def hvac_operation_mode_relation() -> dict[str, Any]:
        return {"hvacSystemFunctionOperationModeRelationData": [{"systemFunctionId": 0, "operationModeId": [0, 1, 2]}]}

    @staticmethod
    def hvac_setpoint_relation() -> dict[str, Any]:
        return {
            "hvacSystemFunctionSetpointRelationData": [
                {"systemFunctionId": 0, "operationModeId": 0, "setpointId": [1]},
                {"systemFunctionId": 0, "operationModeId": 1, "setpointId": [0]},
                {"systemFunctionId": 0, "operationModeId": 2, "setpointId": []},
            ]
        }

    @staticmethod
    def hvac_overrun_description() -> dict[str, Any]:
        return {"hvacOverrunDescriptionData": [{"overrunId": 0, "overrunType": "oneTimeDhw", "affectedSystemFunctionId": [0]}]}

    @staticmethod
    def hvac_overrun_list() -> dict[str, Any]:
        return {"hvacOverrunData": [{"overrunId": 0, "overrunStatus": "inactive"}]}

    @staticmethod
    def setpoint_constraints(entity: tuple[int, ...]) -> dict[str, Any]:
        if entity == DHW_ENTITY:
            return {
                "setpointConstraintsData": [
                    {"setpointId": 0},
                    {"setpointId": 1, "setpointRangeMin": 35, "setpointRangeMax": 70, "setpointStepSize": 1},
                    {"setpointId": 2, "setpointRangeMin": 35, "setpointRangeMax": 70, "setpointStepSize": 1},
                ]
            }
        return {"setpointConstraintsData": [{"setpointId": 0}, {"setpointId": 1}, {"setpointId": 2}]}

    @staticmethod
    def setpoint_description(entity: tuple[int, ...]) -> dict[str, Any]:
        scope = "dhwTemperature" if entity == DHW_ENTITY else "roomAirTemperature"
        return {
            "setpointDescriptionData": [
                {"setpointId": 0, "measurementId": 0},
                {"setpointId": 1, "measurementId": 0, "scopeType": scope, "setpointType": "valueAbsolute", "unit": "degC"},
                {"setpointId": 2, "measurementId": 0},
            ]
        }

    def setpoint_list(self, entity: tuple[int, ...]) -> dict[str, Any]:
        data: list[dict[str, Any]] = [{"setpointId": 0}]
        if entity == DHW_ENTITY and self._state.dhw_target_c is not None:
            data.append({"setpointId": 1, "value": _scaled(self._state.dhw_target_c, -1)})
        else:
            data.append({"setpointId": 1})
        data.append({"setpointId": 2})
        return {"setpointData": data}

    def _queue_hvac_initial_notification_after_state_read(self, entity: tuple[int, ...]) -> None:
        matched = {
            sub
            for sub in self._armed_hvac_initial_notifications
            if sub.server_feature_type == "HVAC" and tuple(sub.server.entity or ()) == entity
        }
        if not matched:
            return
        self._armed_hvac_initial_notifications.difference_update(matched)
        self._pending_initial_notifications.update(matched)
        self._notification_version += 1
        for sub in matched:
            self.recorder.write(
                "hvac_initial_state_notification_queued",
                {
                    "trigger": "hvacSystemFunctionListData_read_completed",
                    "client": sub.client.to_mapping(),
                    "server": sub.server.to_mapping(),
                    "entity": list(entity),
                },
            )

    def _record_parent_mpc_mirror_profile(self) -> None:
        self.recorder.write(
            "parent_mpc_mirror_profile",
            {
                "mode": "heatpump_parent_mpc_mirror",
                "topology": "vr921_field_10_entity_plus_parent_mpc_mirror",
                "parent": {
                    "entity": list(HEATPUMP_ENTITY),
                    "actor": "MonitoredUnit",
                    "use_case": "monitoringOfPowerConsumption",
                    "electrical_connection_feature": ELECTRICAL_FEATURE,
                    "measurement_feature": MEASUREMENT_FEATURE,
                    "measurement_id": MEASUREMENT_ID_POWER_TOTAL,
                    "scope_type": "acPowerTotal",
                    "power_w": self._state.power_w,
                },
                "child_compressor_path_preserved": True,
                "hvac_path_preserved": True,
                "qualification_only": True,
            },
        )

    def _record_parent_mpc_mirror_request(self, entity: tuple[int, ...], keys: tuple[str, ...]) -> None:
        if entity != HEATPUMP_ENTITY:
            return
        interesting = {
            "electricalConnectionDescriptionListData",
            "electricalConnectionParameterDescriptionListData",
            "measurementConstraintsListData",
            "measurementDescriptionListData",
            "measurementListData",
        }
        matched = [key for key in keys if key in interesting]
        if not matched:
            return
        self.recorder.write(
            "parent_mpc_mirror_request",
            {
                "entity": list(entity),
                "commands": matched,
                "power_w": self._state.power_w,
            },
        )

    def _result_error(self, request: SpineDatagram, counter: MessageCounter, error: int = 1) -> dict[str, Any]:
        response = build_result_ok(request=request, local_device_address=self.local_device_address, message_counter=counter.next())
        response["datagram"]["payload"]["cmd"][0]["resultData"]["errorNumber"] = error
        return response

    def handle(self, request: SpineDatagram, counter: MessageCounter) -> dict[str, Any] | None:
        cmd = request.first_command
        if cmd is None:
            return None
        keys = tuple(str(k) for k in cmd)
        self.recorder.write(
            "spine_rx",
            {
                "classifier": request.header.classifier.value,
                "commands": list(keys),
                "source": request.header.source.to_mapping(),
                "destination": request.header.destination.to_mapping(),
                "msg_counter": request.header.message_counter,
                "ack_request": request.header.ack_request,
                "specification_version": request.header.specification_version,
            },
        )

        if request.header.classifier is CmdClassifier.CALL:
            sub = cmd.get("nodeManagementSubscriptionRequestCall")
            if isinstance(sub, Mapping):
                data = sub.get("subscriptionRequest")
                if isinstance(data, Mapping):
                    try:
                        client = SpineAddress.from_mapping(data.get("clientAddress") or {})
                        server = SpineAddress.from_mapping(data.get("serverAddress") or {})
                    except ValueError:
                        self.recorder.write("spine_subscription_rejected", {"reason": "invalid_address"})
                        return self._result_error(request, counter)
                    if not client.device:
                        client = SpineAddress(request.header.source.device, client.entity, client.feature)
                    if not server.device:
                        server = SpineAddress(self.local_device_address, server.entity, server.feature)
                    requested_type = data.get("serverFeatureType")
                    actual_type = self._feature_type_for_address(server)
                    type_ok = requested_type is None or str(requested_type) == actual_type
                    address_ok = server.device == self.local_device_address and actual_type is not None
                    self.recorder.write(
                        "spine_subscription_request",
                        {
                            "client": client.to_mapping(),
                            "server": server.to_mapping(),
                            "server_feature_type": requested_type,
                            "resolved_server_feature_type": actual_type,
                            "accepted": bool(type_ok and address_ok),
                        },
                    )
                    if type_ok and address_ok:
                        subscription = Subscription(client=client, server=server, server_feature_type=actual_type)
                        if subscription not in self._subscriptions:
                            self._subscriptions.append(subscription)
                            if actual_type == "Measurement":
                                self._pending_initial_notifications.add(subscription)
                                self._notification_version += 1
                            elif actual_type == "HVAC":
                                # GridX first performs its initialization reads. Queue the first
                                # HVAC state notification only after hvacSystemFunctionListData has
                                # been read, targeting the exact v0.1.16/v0.1.17 stall point.
                                self._armed_hvac_initial_notifications.add(subscription)
                        self.recorder.write(
                            "spine_subscription_added",
                            {"client": client.to_mapping(), "server": server.to_mapping(), "server_feature_type": actual_type},
                        )
                        if actual_type == "Measurement":
                            self.recorder.write("measurement_subscription", {"client": client.to_mapping(), "server": server.to_mapping()})
                        return build_result_ok(request=request, local_device_address=self.local_device_address, message_counter=counter.next())
                return self._result_error(request, counter)

            delete = cmd.get("nodeManagementSubscriptionDeleteCall")
            if isinstance(delete, Mapping):
                data = delete.get("subscriptionDelete")
                if isinstance(data, Mapping):
                    try:
                        client = SpineAddress.from_mapping(data.get("clientAddress") or {})
                        server = SpineAddress.from_mapping(data.get("serverAddress") or {})
                    except ValueError:
                        return self._result_error(request, counter)
                    if not client.device:
                        client = SpineAddress(request.header.source.device, client.entity, client.feature)
                    if not server.device:
                        server = SpineAddress(self.local_device_address, server.entity, server.feature)
                    before = len(self._subscriptions)
                    removed = [item for item in self._subscriptions if item.client == client and item.server == server]
                    self._subscriptions = [item for item in self._subscriptions if not (item.client == client and item.server == server)]
                    for item in removed:
                        self._pending_initial_notifications.discard(item)
                        self._armed_hvac_initial_notifications.discard(item)
                    if removed:
                        self._notification_version += 1
                    self.recorder.write(
                        "spine_subscription_deleted",
                        {"client": client.to_mapping(), "server": server.to_mapping(), "removed": before - len(self._subscriptions)},
                    )
                    return build_result_ok(request=request, local_device_address=self.local_device_address, message_counter=counter.next())

            self.recorder.write("shadow_control_blocked", {"classifier": "call", "commands": list(keys)})
            return self._result_error(request, counter)

        if request.header.classifier is CmdClassifier.WRITE:
            self.recorder.write("shadow_control_blocked", {"classifier": "write", "commands": list(keys)})
            return self._result_error(request, counter)
        if request.header.classifier is not CmdClassifier.READ:
            return None

        entity = self._entity_from_request(request)
        self._record_parent_mpc_mirror_request(entity, keys)
        command: dict[str, Any] | None = None
        if "nodeManagementDetailedDiscoveryData" in cmd:
            command = {"nodeManagementDetailedDiscoveryData": self.detailed_discovery()}
        elif "nodeManagementDestinationListData" in cmd:
            command = {"nodeManagementDestinationListData": self.destination_list()}
        elif "nodeManagementSubscriptionData" in cmd:
            command = {"nodeManagementSubscriptionData": self.subscription_data()}
        elif "nodeManagementUseCaseData" in cmd:
            self._record_parent_mpc_mirror_profile()
            command = {"nodeManagementUseCaseData": self.use_cases()}
        elif "deviceClassificationManufacturerData" in cmd:
            command = {"deviceClassificationManufacturerData": self.manufacturer_data()}
        elif "deviceClassificationUserData" in cmd:
            command = {"deviceClassificationUserData": self.classification_user_data(entity)}
        elif "measurementConstraintsListData" in cmd:
            command = {"measurementConstraintsListData": self.measurement_constraints(entity)}
        elif "measurementDescriptionListData" in cmd:
            command = {"measurementDescriptionListData": self.measurement_description(entity)}
        elif "measurementListData" in cmd:
            measurement_payload = self.measurement_list(entity)
            self._record_measurement_value_semantics(
                entity=entity,
                payload=measurement_payload,
                delivery="read_reply",
            )
            command = {"measurementListData": measurement_payload}
        elif "electricalConnectionDescriptionListData" in cmd:
            command = {"electricalConnectionDescriptionListData": self.electrical_connection_description()}
        elif "electricalConnectionParameterDescriptionListData" in cmd:
            command = {"electricalConnectionParameterDescriptionListData": self.electrical_description()}
        elif "smartEnergyManagementPsData" in cmd:
            command = {"smartEnergyManagementPsData": self.smart_energy_management_ps_data()}
        elif "hvacOperationModeDescriptionListData" in cmd:
            command = {"hvacOperationModeDescriptionListData": self.hvac_operation_modes()}
        elif "hvacSystemFunctionDescriptionListData" in cmd:
            command = {"hvacSystemFunctionDescriptionListData": self.hvac_system_function_description(entity)}
        elif "hvacSystemFunctionListData" in cmd:
            command = {"hvacSystemFunctionListData": self.hvac_system_function_list(entity)}
            self._queue_hvac_initial_notification_after_state_read(entity)
        elif "hvacSystemFunctionOperationModeRelationListData" in cmd:
            command = {"hvacSystemFunctionOperationModeRelationListData": self.hvac_operation_mode_relation()}
        elif "hvacSystemFunctionSetpointRelationListData" in cmd:
            command = {"hvacSystemFunctionSetpointRelationListData": self.hvac_setpoint_relation()}
        elif "hvacOverrunDescriptionListData" in cmd:
            command = {"hvacOverrunDescriptionListData": self.hvac_overrun_description()}
        elif "hvacOverrunListData" in cmd:
            command = {"hvacOverrunListData": self.hvac_overrun_list()}
        elif "setpointConstraintsListData" in cmd:
            command = {"setpointConstraintsListData": self.setpoint_constraints(entity)}
        elif "setpointDescriptionListData" in cmd:
            command = {"setpointDescriptionListData": self.setpoint_description(entity)}
        elif "setpointListData" in cmd:
            command = {"setpointListData": self.setpoint_list(entity)}
        if command is None:
            return None
        return build_reply_datagram(
            request=request,
            local_device_address=self.local_device_address,
            command=command,
            message_counter=counter.next(),
        )

    def notifications(self, counter: MessageCounter) -> tuple[dict[str, Any], ...]:
        result: list[dict[str, Any]] = []
        completed_initial: set[Subscription] = set()
        for sub in self._subscriptions:
            entity = tuple(sub.server.entity or COMPRESSOR_ENTITY)
            initial = sub in self._pending_initial_notifications
            command: dict[str, Any] | None = None

            if sub.server_feature_type == "Measurement":
                payload = self.measurement_list(entity)
                if payload["measurementData"]:
                    self._record_measurement_value_semantics(
                        entity=entity,
                        payload=payload,
                        delivery="notify",
                    )
                    command = {"measurementListData": payload}
                    if initial:
                        completed_initial.add(sub)
            elif sub.server_feature_type == "HVAC" and initial:
                payload = self.hvac_system_function_list(entity)
                command = {"hvacSystemFunctionListData": payload}
                completed_initial.add(sub)
                self.recorder.write(
                    "hvac_initial_state_notification_prepared",
                    {
                        "client": sub.client.to_mapping(),
                        "server": sub.server.to_mapping(),
                        "entity": list(entity),
                        "payload": payload,
                    },
                )

            if command is None:
                continue
            source = SpineAddress(
                self.local_device_address,
                sub.server.entity or COMPRESSOR_ENTITY,
                sub.server.feature if sub.server.feature is not None else MEASUREMENT_FEATURE,
            )
            result.append(
                {
                    "datagram": {
                        "header": {
                            "specificationVersion": "1.3.0",
                            "addressSource": source.to_mapping(),
                            "addressDestination": sub.client.to_mapping(),
                            "msgCounter": counter.next(),
                            "cmdClassifier": "notify",
                        },
                        "payload": {"cmd": [command]},
                    }
                }
            )

        self._pending_initial_notifications.difference_update(completed_initial)
        return tuple(result)
