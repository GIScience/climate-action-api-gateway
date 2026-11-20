import logging
from datetime import timedelta
from enum import StrEnum
from typing import Optional, Set
from uuid import UUID

import climatoology
import geojson_pydantic
from celery import Celery
from celery.result import AsyncResult
from climatoology.app.exception import VersionMismatchError
from climatoology.app.plugin import PluginInfoTable, extract_plugin_id
from climatoology.app.settings import EXCHANGE_NAME, CABaseSettings
from climatoology.base.baseoperator import AoiProperties
from climatoology.base.plugin_info import DEFAULT_LANGUAGE, PluginInfoFinal
from climatoology.store.database.database import BackendDatabase
from climatoology.store.exception import InfoNotReceivedError
from climatoology.store.object_store import S3Storage, Storage
from fastapi_cache import Coder
from ordered_set import OrderedSet
from pydantic import ValidationError
from pydantic_extra_types.language_code import LanguageAlpha2
from pydantic_settings import BaseSettings, SettingsConfigDict
from semver import Version
from sqlalchemy import select
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)


class CacheOverrides(StrEnum):
    FOREVER = 'forever-cache'
    NEVER = 'no-cache'


class PluginStatus(StrEnum):
    ONLINE = 'online'
    OFFLINE = 'offline'


class PluginInfoResponse(PluginInfoFinal, Coder):
    online: bool = False

    @classmethod
    def encode(cls, value: 'PluginInfoResponse') -> bytes:
        return value.model_dump_json().encode()

    @classmethod
    def decode(cls, value: bytes) -> 'PluginInfoResponse':
        return cls.model_validate_json(value.decode())


class SenderSettings(BaseSettings):
    assert_plugin_version: bool = True
    assert_db_status: bool = True
    task_send_sent_event: bool = True
    result_expires: Optional[int] = None
    deduplicate_computations: bool = True

    model_config = SettingsConfigDict(env_file='.env.sender')


class CelerySender:
    def __init__(self):
        sender_config = SenderSettings()

        # we require the user to set the settings via a .env file or via env variables
        # noinspection PyArgumentList
        settings = CABaseSettings()

        self.celery_app = CelerySender.construct_celery_app(settings, sender_config)

        self.assert_plugin_version = sender_config.assert_plugin_version

        self.storage = CelerySender.construct_storage(settings)

        self.backend_db = BackendDatabase(
            connection_string=settings.db_connection_string,
            user_agent=f'CeleryPlatform/{climatoology.__version__}',
            assert_db_status=sender_config.assert_db_status,
        )
        self.deduplicate_computations = sender_config.deduplicate_computations

    @staticmethod
    def construct_celery_app(settings: CABaseSettings, sender_config: SenderSettings) -> Celery:
        celery_app = Celery(
            'sender',
            broker=settings.broker_connection_string,
            backend=settings.backend_connection_string,
        )

        celery_app.conf.update(**sender_config.model_dump(exclude={'assert_plugin_version'}))
        return celery_app

    @staticmethod
    def construct_storage(settings: CABaseSettings) -> Storage:
        s3_user_agent = settings.s3_user_agent or 'ca-api-gateway'
        return S3Storage(
            host=settings.s3_host,
            port=settings.s3_port,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_bucket,
            secure=settings.s3_secure,
            user_agent=s3_user_agent,
        )

    def list_active_plugins(self) -> Set[str]:
        """Retrieve a list of active workers. Ping them and return the ones that have a 'compute' task.

        :return: List of plugin ids
        """
        available_tasks = self.celery_app.control.inspect().registered() or dict()
        plugins = {extract_plugin_id(k) for k, v in available_tasks.items() if 'compute' in v}

        log.debug(f'Active plugins: {plugins}.')

        return plugins

    def get_plugin_status(self, plugin_id: str) -> PluginStatus:
        if plugin_id in self.list_active_plugins():
            return PluginStatus.ONLINE

        return PluginStatus.OFFLINE

    def list_all_plugins(self, lang: LanguageAlpha2 = DEFAULT_LANGUAGE) -> list[PluginInfoResponse]:
        """Retrieve a list of all plugins and whether or not they are online."""
        active_plugins = list(self.list_active_plugins())
        active_plugins.sort()

        plugin_infos = []
        collected_info_ids = []
        with Session(self.backend_db.engine) as session:
            for info_lang in OrderedSet([lang, DEFAULT_LANGUAGE]):
                info_query = select(PluginInfoTable).where(
                    PluginInfoTable.latest,
                    PluginInfoTable.language == info_lang,
                    PluginInfoTable.id.not_in(collected_info_ids),
                )
                result_scalars = session.scalars(info_query)
                result = result_scalars.all()

                for info in result:
                    try:
                        valid_info = PluginInfoResponse.model_validate(info)
                    except ValidationError as e:
                        log.warning(f'Plugin info of {info.id} is in a broken state in the database.', exc_info=e)
                        continue

                    if info.id in active_plugins:
                        valid_info.online = True

                    plugin_infos.append(valid_info)
                    collected_info_ids.append(info.id)

        return plugin_infos

    def request_info(
        self, plugin_id: str, lang: LanguageAlpha2 = DEFAULT_LANGUAGE, version: Optional[Version] = None
    ) -> PluginInfoResponse:
        log.debug(f"Requesting 'info' from {plugin_id}.")
        info_return = self.backend_db.read_info(plugin_id=plugin_id, language=lang, plugin_version=version)

        if self.assert_plugin_version and not info_return.library_version.is_compatible(climatoology.__version__):
            # This means that feature releases of climatoology must be deployed on the gateway if they want to be used
            # in the plugins even if they don't impact the relation between the two (e.g. adding a new utility) i.e.
            # the gateway has to be at the pinnacle of our software stack.
            # This gives us the freedom to add features to plugins that REQUIRE support from the gateway, as long as the
            # feature does not impact older plugins.
            # Because the gateway version dictates the database state, this also ensures that the database is always kept up to date.
            raise VersionMismatchError(
                f'Refusing to register plugin '
                f'{info_return.name} in version {info_return.version} due to a climatoology library '
                f'version mismatch. '
                f'Local library version: {climatoology.__version__} <-> '
                f'Plugin library version: {info_return.library_version}'
            )

        status = self.get_plugin_status(plugin_id)
        is_online = True if status == PluginStatus.ONLINE else False
        info_response = PluginInfoResponse(**info_return.model_dump(), online=is_online)

        return info_response

    def send_compute_request(
        self,
        plugin_id: str,
        aoi: geojson_pydantic.Feature[geojson_pydantic.MultiPolygon, AoiProperties],
        params: dict,
        correlation_uuid: UUID,
        lang: LanguageAlpha2 = DEFAULT_LANGUAGE,
        override_shelf_life: Optional[CacheOverrides] = None,
        task_time_limit: float = None,
        q_time: float = None,
        is_demo: bool = False,
    ) -> AsyncResult:
        # Warning: task_time_limit is currently untested in the automated testing suite due to testing configuration
        # issues. It was interactively tested at the time of implementation. Note that time limits requires the gevent
        # or prefork pool: https://docs.celeryq.dev/en/stable/userguide/workers.html#time-limits

        assert aoi.properties is not None, 'AOI properties are required'

        match override_shelf_life:
            case CacheOverrides.FOREVER:
                computation_shelf_life = None
            case CacheOverrides.NEVER:
                computation_shelf_life = timedelta(0)
            case _:
                plugin_info = self.request_info(plugin_id)
                computation_shelf_life = (
                    plugin_info.computation_shelf_life if self.deduplicate_computations else timedelta(0)
                )

        plugin_key = self.backend_db.read_info_key(plugin_id=plugin_id, language=lang)
        if plugin_key is None:
            if lang == DEFAULT_LANGUAGE:
                raise InfoNotReceivedError(
                    f'Plugin {plugin_id} not available in requested language or {DEFAULT_LANGUAGE}'
                )
            return self.send_compute_request(
                plugin_id=plugin_id,
                aoi=aoi,
                params=params,
                correlation_uuid=correlation_uuid,
                lang=DEFAULT_LANGUAGE,
                override_shelf_life=override_shelf_life,
                task_time_limit=task_time_limit,
                q_time=q_time,
                is_demo=is_demo,
            )

        # Register the task now, before it gets queued
        deduplicated_correlation_uuid = self.backend_db.register_computation(
            plugin_key=plugin_key,
            computation_shelf_life=computation_shelf_life,
            correlation_uuid=correlation_uuid,
            requested_params=params,
            aoi=aoi,
            is_demo=is_demo,
            language=lang,
        )

        if deduplicated_correlation_uuid == correlation_uuid:
            return self.celery_app.send_task(
                name='compute',
                kwargs={'aoi': aoi.model_dump(mode='json'), 'params': params, 'lang': lang},
                task_id=str(correlation_uuid),
                routing_key=plugin_id,
                exchange=EXCHANGE_NAME,
                time_limit=task_time_limit,
                expires=q_time,
            )
        else:
            log.info(
                f'Computation request {correlation_uuid} is deduplicated with computation {deduplicated_correlation_uuid}'
            )
            return AsyncResult(id=str(deduplicated_correlation_uuid), app=self.celery_app)
