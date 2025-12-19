# -*- config:utf-8 -*-
from surge import Surge
from surge.database import db

from sanic.request import Request

from sqlalchemy import func, inspect, event
from sqlalchemy.orm import DeclarativeMeta, declarative_base, attributes
from sqlalchemy.orm.query import Query
from sqlalchemy.orm.properties import ColumnProperty
from sqlalchemy.sql.selectable import Select
from decimal import Decimal

from utils import await_if_needed, isoformat_compat
from inspect import iscoroutinefunction, signature


import datetime


try:
    from surge.forms import Form
except ImportError:
    class Form:
        pass


class SelectWrapper(Select):
    inherit_cache = True

    async def execute(self, query_hash=None):
        return await db.session.execute(self, _query_hash=query_hash)

    async def first(self):
        return (await self.execute()).scalars().first()

    async def all(self):
        return (await self.execute()).scalars().all()

    async def count(self) -> int:
        """No need to call the cache because we call first() which will then call it"""
        request = SelectWrapper(func.count()).select_from(self.subquery())
        return await request.first()


class DBMeta(DeclarativeMeta):
    @property
    def query(self):
        return SelectWrapper(self)


BaseModel = declarative_base(metaclass=DBMeta)


def get_model(name: str):
    for mapper in BaseModel.registry.mappers:
        if mapper.class_.__name__ == name:
            return mapper.class_

    raise LookupError(f'Class {name} was not found.')


class ORModel(BaseModel):
    __abstract__ = True

    @classmethod
    async def create(cls, form=None, **kwargs):
        if form:
            if not isinstance(form, Form):
                raise Exception("Given form \"{0}\" in Model must be an instance of utils.forms.BaseForm".format(form.__class__.__name__))

            kwargs = form.asdict()

        instance = cls()
        await instance._apply_obj(kwargs)
        return instance

    def __repr__(self):
        return '{} (id: {})'.format(str(self.__class__.__name__), getattr(self, 'id', None))

    async def update(self, form=None, **kwargs):
        if form:
            if not isinstance(form, Form):
                raise Exception("Given form \"{0}\" in Model must be an instance of utils.forms.BaseForm".format(form.__class__.__name__))

            kwargs = form.asdict()

        await self._apply_obj(kwargs)
        return self

    async def _apply_obj(self, obj):
        for attr, value in obj.items():
            if attr == 'id':
                continue

            if attr.startswith('is_') and not hasattr(self, attr) and hasattr(self, attr[3:]):
                """We have a boolean that is a match without the is_ prefix so we replace"""
                attr = attr[3:]

            method = getattr(self, 'set_{0}'.format(attr), None)
            if method and callable(method):
                await await_if_needed(method, value)
            else:
                setattr(self, attr, value)

    async def save(self):
        """
        do_propagate = False
        keys = None
        if isinstance(self, LiveEvents) and getattr(self, '_propagate_events', True):  # Defaults is true for propagate events
            changes = None  # Will be empty for a new document, and we will serialize fully
            do_propagate = True
            # We only push changes for LiveEvents object that can be serialized
            if self.id is not None:  # Update
                state = inspect(self)
                local_mapping = getattr(self, '__local_mapping__', {})
                keys = []
                for attr in state.attrs:
                    history = state.get_history(attr.key, True)
                    if history.has_changes():
                        key = attr.key
                        if local_mapping.get(key):
                            key = local_mapping[key]

                        keys.append(key)

                '''
                # We removed that part because we realized we could push changes that were not expected
                # (not serializable) and for the ones that were, they could send invalid mapping
                # for instance, a "read" boolean would be sent as-is, instead of the proper mapping "is_read"
                # By relying only on the serializer, we ensure that only the expected changes are sent
                # Also, we added a `enforce` parameter for the serializer, to allow only the keys that are present
                if '__jsonserialize__' in self and keys:
                    # Use the serializer
                    changes = await self.serialize(column=keys)
                else:
                    for key in keys:
                        if hasattr(self, 'get_{}'.format(key)):
                            changes[key] = await await_if_needed(getattr(self, 'get_{}'.format(key)))
                        else:
                            changes[key] = getattr(self, key)
                '''
        """
        try:
            is_new = self.id is None
        except AttributeError:
            identity = inspect(self).identity
            is_new = identity is None or identity[0] is None

        await db.write.add(self)
        await db.write.flush()

        # _propagate_events could be None or True for us to accept. Only false disables it
        if issubclass(self.__class__, LiveEvents) and getattr(self, '_propagate_events', True) is not False:
            changes = None
            if is_new:
                # For new documents, we always serialize fully
                changes = await self.serialize(enforce=True)
            else:
                if getattr(self, '_history', None) is not None and len(self._history) > 0:
                    local_mapping = getattr(self, '__local_mapping__', None)
                    if local_mapping:
                        keys = []
                        for key in self._history.keys():
                            if local_mapping.get(key):
                                key = local_mapping[key]

                            # testing callable getter
                            getter = getattr(self, 'get_{}'.format(key), None)
                            if getter and (callable(getter) or iscoroutinefunction(getter)):
                                key = 'get_' + key

                            keys.append(key)
                    else:
                        keys = list(self._history.keys())

                    changes = await self.serialize(columns=keys, enforce=True)

            if changes:
                await await_if_needed(
                    self.propagate,
                    'INSERT' if is_new else 'UPDATE',
                    changes
                )

        if hasattr(self, '_history'):
            self._history = {}

        return self

    async def delete(self):
        await db.write.delete(self)
        await db.write.commit()
        if hasattr(self, 'propagate') and callable(self.propagate):
            await await_if_needed(self.propagate, 'DELETE')

        return True

    def get_history(self):
        if hasattr(self, '_history'):
            return self._history

        return {}

    def has_changes(self, keys):
        history = self.get_history()
        if history:
            return any(k in history for k in keys)

        return False

    @classmethod
    def on_change_attribute(cls, target, value, oldvalue, initiator):
        if oldvalue is attributes.NO_VALUE:
            oldvalue = None

        if oldvalue == value:
            return value

        if not hasattr(target, '_history'):
            target._history = {}

        target._history[initiator.key] = oldvalue
        return value

    @classmethod
    def __declare_last__(cls):
        # if cls is not a subclass of LiveEvents, we do not listen to changes
        track_changes = getattr(cls, '__track_changes__', None)
        if not track_changes:
            return

        if isinstance(track_changes, bool):
            mapper = inspect(cls)
            keys = []
            for prop in mapper.attrs:
                if isinstance(prop, ColumnProperty):
                    keys.append(prop.key)

            track_changes = keys

        if track_changes:
            for key in track_changes:
                attr = getattr(cls, key)
                event.listen(attr, "set", cls.on_change_attribute, retval=True)


class JsonSerializer:
    def __init__(self, request: Request = None):
        self.request = request

    async def serialize_all(self, items):
        return await self.paginate(items, limit=None)

    async def paginate(self, items, limit=20, page=0):
        if self.request:
            try:
                new_limit = int(self.request.args.get('limit', limit))
                assert new_limit > 2
                assert new_limit <= 100
                limit = new_limit
            except (ValueError, TypeError, AssertionError):
                pass

            try:
                page = int(self.request.args.get('page', page))
                assert page >= 0
            except (ValueError, TypeError, AssertionError):
                page = 0

        result = {
            'has_more': False,
            'data': []
        }

        max_limit = None
        if limit:
            result['limit'] = limit
            result['page'] = page
            result['has_more'] = True
            max_limit = limit + 1

            if isinstance(items, (SelectWrapper, Query)):
                rows = await items.limit(max_limit).offset(page * limit).all()
            else:
                offset_start = page * limit
                offset_end = ((page + 1) * limit) + 1
                rows = items[offset_start:offset_end]
        else:
            if isinstance(items, (SelectWrapper, Query)):
                rows = await items.all()
                max_limit = await items.count()
            else:
                rows = items
                max_limit = len(items)

            limit = max_limit

        for x in range(0, max_limit):
            try:
                entry = rows[x]
            except IndexError:
                result['has_more'] = False
                break

            if x >= limit:
                break

            result['data'].append(await self.simple_serializer(entry))

        return result

    async def simple_serializer(self, entry):
        if hasattr(entry, 'serialize') and callable(getattr(entry, 'serialize')):
            return await getattr(entry, 'serialize')(request=self.request)

        try:
            return {'id': entry.id, 'display': str(entry)}
        except AttributeError:
            if isinstance(entry, dict):
                return entry

            return str(entry)

    async def serialize(self, prop):
        if prop is None:
            return None
        elif isinstance(prop, (float, int, str)):
            return prop
        elif isinstance(prop, Decimal):
            return float(prop)
        elif isinstance(prop, JsonSerializable):
            return await prop.serialize()
        elif isinstance(prop, ORModel):
            return await self.simple_serializer(prop)
        elif isinstance(prop, list):
            # Can be a list of direct item, or a list from a m2m
            # If it's a direct item, we go for it
            # If it's a m2m, we get the details of the related object
            # result[key] = await JsonSerializer(request).serialize_all(prop)
            result = []
            for item in prop:
                result.append(await self.serialize(item))

            return result
        elif isinstance(prop, (datetime.datetime, datetime.date)):
            return isoformat_compat(prop)
        elif isinstance(prop, dict):
            processed = {}
            for k in prop:
                processed[k] = await self.serialize(prop[k])

            return processed
        else:
            Surge.logger.info('')
            Surge.logger.info('UNKNOWN PROPERTY TO BE SERIALIZED:')
            Surge.logger.info(prop.__class__)
            Surge.logger.info(prop)
            Surge.logger.info('')

            return str(prop)

class JsonSerializable:
    __jsonserialize__ = ['id', ('__str__', 'display')]

    async def serialize(self, columns=None, request=None, enforce=False):
        """
        Serialize the current object with the given columns
        Eventually apply the request when present, when calling the serializer
        param `enforce` - when set to true - will only keep the columns from `columns` that are defined in `__jsonserialize__`
        """
        if not columns:
            columns = self.__jsonserialize__
            if callable(columns):
                columns = await await_if_needed(columns, request)

            enforce = False  # No need to enforce since we take the default columns

        if enforce:
            assert columns is not None, "Columns must be provided when enforcing serialization"
            original_columns = self.__jsonserialize__
            if callable(original_columns):
                original_columns = await await_if_needed(original_columns, request)

            if original_columns != columns:
                output_columns = []
                for col in original_columns:
                    if isinstance(col, (tuple, list)):
                        if col[0] in columns:
                            output_columns.append(col)
                    elif col in columns:
                        output_columns.append(col)

                columns = output_columns

        serializer = JsonSerializer(request)
        result = {}
        for column in columns:
            key = column

            if isinstance(column, (tuple, list)):
                key = column[1]
                column = column[0]

            prop = None
            if column.find('.') != -1:
                parts = column.split('.')
                prop = self
                for part in parts:
                    if not prop:
                        break
                    prop = getattr(prop, part, None)
            else:
                prop = getattr(self, column, None)

            if callable(prop) or iscoroutinefunction(prop):
                # In case we want to serialize a method
                if key[0:4] == 'get_':
                    key = key[4:]

                # We inspect to see if it asks for a request
                inspect_args = list(signature(prop).parameters.keys())
                args = []
                for arg in inspect_args:
                    if arg == 'request':
                        args.append(request)

                prop = await await_if_needed(prop, *args)

            result[key] = await serializer.serialize(prop)

            # We add a _ts for datetime objects
            if isinstance(prop, datetime.datetime):
                # In case of a date, we output a timestamp
                result[key + '_ts'] = int(prop.timestamp() * 1000)
            elif isinstance(prop, datetime.date):
                # In case of a date, we output a timestamp
                result[key + '_ts'] = int(datetime.datetime.combine(prop, datetime.datetime.min.time()).timestamp() * 1000)

        return result


class LiveEvents(JsonSerializable):
    __track_changes__ = True

    def disable_propagation(self):
        self._propagate_events = False

    def enable_propagation(self):
        self._propagate_events = True

    def is_propagation_enabled(self):
        if not hasattr(self, '_propagate_events'):
            self._propagate_events = True

        return self._propagate_events

    async def get_root_id(self) -> str:
        return str(self.root_id)

    async def _send(self, root_id, action, col, target_id, document=None):
        from utils.stream import StreamProvider  # If placed at root, we have a circular import ...
        async with StreamProvider(root_id) as provider:
            await provider.prepare(action=action, col=col, target_id=target_id, document=document)

    @db.post_process
    async def propagate(self, event, document=None):
        if not self.is_propagation_enabled():
            # No need to go further if propagation is disabled
            return

        if event == 'UPDATE' and not document:
            return

        root_id = await self.get_root_id()
        if root_id is None:
            return

        if event != 'DELETE' and document is None:
            document = await self.serialize()

        target_id = self.id
        if getattr(self, 'get_target_id', None):
            target_id = self.get_target_id()

        await self._send(
            root_id,
            event,  # Action
            getattr(self, '__collection_name__', self.__table__.name),  # Col
            target_id,
            document=document
        )
