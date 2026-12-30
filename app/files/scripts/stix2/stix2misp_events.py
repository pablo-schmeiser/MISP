#!/usr/bin/env python3
"""One MISP event per Report or Grouping of a STIX 2 bundle.

misp-stix either merges every Report of a bundle into one event, or repeats
what no Report references in each of them. Converting one bundle per Report
avoids both, and leaves it the metadata of the Report itself."""

import re
from collections import Counter, defaultdict
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

CONTAINERS = ('report', 'grouping')
# The property holding what these objects are about
RECORDS = {
    'relationship': 'source_ref', 'sighting': 'sighting_of_ref',
    'note': 'object_refs', 'opinion': 'object_refs'
}
DEFINITIONS = ('identity', 'marking-definition', 'extension-definition')


def _references(value, skip=None):
    if isinstance(value, list):
        for item in value:
            yield from _references(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.startswith('extension-definition--'):
                yield key
            if key == skip:
                continue
            if key.endswith('_ref') and isinstance(item, str):
                yield item
            elif key.endswith('_refs') and isinstance(item, list):
                yield from (ref for ref in item if isinstance(ref, str))
            else:
                yield from _references(item)


class _Splitter:
    def __init__(self, bundle):
        self.objects = {}
        for stix_object in bundle['objects']:
            known = self.objects.get(stix_object['id'], {})
            if (
                str(known.get('modified', ''))
                <= str(stix_object.get('modified', ''))
            ):
                self.objects[stix_object['id']] = stix_object
        self.records = defaultdict(list)
        for stix_object in self.objects.values():
            subjects = stix_object.get(RECORDS.get(stix_object['type']), [])
            if isinstance(subjects, str):
                subjects = [subjects]
            for subject in subjects:
                self.records[subject].append(stix_object)

    def _collect(self, seeds, every_relationship=False):
        """The seeds, what they reference, and what is recorded about them."""
        collected = {}
        relationships = []
        todo = list(reversed(seeds))
        while todo:
            object_id = todo.pop()
            stix_object = self.objects.get(object_id)
            if stix_object is None or object_id in collected:
                continue
            object_type = stix_object['type']
            if object_type in CONTAINERS and object_id not in seeds:
                continue
            collected[object_id] = stix_object
            todo.extend(_references(
                # What else a note is about is no part of this event
                stix_object,
                'object_refs' if object_type in ('note', 'opinion') else None
            ))
            for record in self.records[object_id]:
                if (
                    record['type'] != 'relationship' or every_relationship
                    or object_type == 'indicator'
                ):
                    todo.append(record['id'])
                else:
                    # Following each one would add all that is known about a
                    # threat actor to every Report naming it
                    relationships.append(record)
            if not todo:
                todo.extend(
                    record['id'] for record in relationships
                    if record.get('target_ref') in collected
                )
                relationships = []
        return list(collected.values())

    def split(self):
        reports = sorted(
            (
                stix_object for stix_object in self.objects.values()
                if stix_object['type'] in CONTAINERS
            ),
            key=lambda report: (str(report.get('created')), report['id'])
        )
        claimed = set()
        for report in reports:
            objects = self._collect([report['id']])
            claimed.update(stix_object['id'] for stix_object in objects)
            yield report, objects
        rest = [
            object_id for object_id, stix_object in self.objects.items()
            if object_id not in claimed
            and stix_object['type'] not in (*DEFINITIONS, *RECORDS)
        ]
        if rest:
            yield None, self._collect(rest, every_relationship=True)


def split_bundle(bundle):
    """Yields the id of each Report, None for the rest, and its bundle."""
    for report, objects in _Splitter(bundle).split():
        if report is None:
            yield None, {**bundle, 'objects': objects}
        else:
            bundle_id = f"bundle--{report['id'].split('--')[-1]}"
            yield report['id'], {
                **bundle, 'id': bundle_id, 'objects': objects
            }


def _is_misstated(pattern):
    # A wildcard would become part of the value, and a file name without its
    # folder matches files like /usr/sbin/systemd-logind on every host
    return ' LIKE ' in pattern or (
        'file:' in pattern and 'hashes' not in pattern
        and ('parent_directory_ref' in pattern or 'directory:' in pattern)
    )


def keep_patterns(bundle, loaded_ids):
    """The bundle with each pattern left as it is that misp-stix would drop as
    invalid or turn into values meaning something else, None without any."""
    objects = [
        # misp-stix keeps, and stix2 does not validate, a type it does not know
        {**stix_object, 'pattern_type': 'stix-verbatim'}
        if stix_object.get('pattern_type') == 'stix' and (
            stix_object['id'] not in loaded_ids
            or _is_misstated(stix_object['pattern'])
        ) else stix_object
        for stix_object in bundle['objects']
    ]
    if objects != bundle['objects']:
        return {**bundle, 'objects': objects}


def _seconds(stix_object):
    return int(stix_object['modified'].timestamp())


def _derived_uuid(*values):
    return str(uuid5(NAMESPACE_URL, ' '.join(map(str, values))))


def _context_tags(stix_object):
    for field, name in (
        ('report_types', 'report-type'), ('indicator_types', 'indicator-type')
    ):
        for value in stix_object.get(field, []):
            yield f'stix:{name}="{value}"'
    if stix_object['type'] == 'grouping' and stix_object.get('context'):
        yield f'stix:grouping-context="{stix_object["context"]}"'
    for phase in stix_object.get('kill_chain_phases', []):
        yield (
            f'stix:kill-chain-phase="{phase["kill_chain_name"]}:'
            f'{phase["phase_name"]}"'
        )
    if stix_object['type'] == 'indicator':
        yield from stix_object.get('labels', [])


def _add_tags(element, names):
    tags = element.setdefault('Tag', [])
    known = {tag['name'] for tag in tags}
    tags.extend({'name': name} for name in dict.fromkeys(names)
                if name not in known)


def _reference_comment(reference):
    return ': '.join(filter(None, (
        reference['source_name'], reference.get('description')
    )))


def _reference_attributes(report, timestamp):
    seen = set()
    for reference in report.get('external_references', []):
        value = reference.get('url') or reference.get('external_id')
        if not value or value in seen:
            continue
        seen.add(value)
        if 'url' in reference:
            attribute_type = 'link'
        elif re.fullmatch(r'CVE-\d{4}-\d{4,}', value, re.IGNORECASE):
            attribute_type = 'vulnerability'
        else:
            attribute_type = 'text'
        yield {
            'uuid': _derived_uuid(report['id'], value),
            'type': attribute_type, 'category': 'External analysis',
            'value': value, 'to_ids': False, 'timestamp': str(timestamp),
            'comment': _reference_comment(reference)
        }


def _complete_element(element, stix_object, from_misp):
    # Random or missing after a conversion: each update would repeat them
    for reference in element.get('ObjectReference', []):
        reference['uuid'] = _derived_uuid(
            element['uuid'], reference['referenced_uuid'],
            reference['relationship_type']
        )
    for sighting in element.get('Sighting', []):
        sighting.setdefault('uuid', _derived_uuid(
            element['uuid'], sighting.get('date_sighting'),
            sighting.get('type'),
            sighting.get('Organisation', {}).get('uuid')
        ))
    for galaxy in element.get('Galaxy', []):
        galaxy['GalaxyCluster'].sort(key=lambda cluster: cluster['uuid'])
    if stix_object is None:
        return
    element.setdefault('timestamp', str(_seconds(stix_object)))
    if stix_object['type'] != 'indicator':
        return
    if not element.get('comment') and 'description' in stix_object:
        element['comment'] = stix_object['description']
    if not from_misp and 'external_references' in stix_object:
        element['comment'] = ' - '.join(filter(None, (
            element.get('comment'),
            *(
                ' '.join(filter(None, (
                    _reference_comment(reference),
                    reference.get('url') or reference.get('external_id')
                )))
                for reference in stix_object['external_references']
            )
        )))
    positions = Counter()
    for attribute in element.get('Attribute', [element]):
        if attribute is not element and not from_misp:
            # Random or made of the value: a changed one would be added to the
            # object instead of replacing the former
            relation = attribute['object_relation']
            attribute['uuid'] = _derived_uuid(
                element['uuid'], relation, positions[relation]
            )
            positions[relation] += 1
        if not from_misp:
            _add_tags(attribute, _context_tags(stix_object))
        if stix_object.get('revoked'):
            attribute['to_ids'] = False
            _add_tags(attribute, ['stix:revoked="true"'])


def complete_event(event, report_id, objects, from_misp):
    """Adds what misp-stix leaves out of the event."""
    objects = {stix_object['id']: stix_object for stix_object in objects}
    report = objects.get(report_id)
    dated = [
        stix_object for stix_object in objects.values()
        if stix_object['type'] not in DEFINITIONS
        and isinstance(stix_object.get('modified'), datetime)
    ]
    # A sighting newer than a MISP event is no update of that event
    if dated and not (from_misp and report):
        event['timestamp'] = str(max(map(_seconds, dated)))
    by_uuid = {}
    for stix_object in dated:
        uuid = stix_object['id'].split('--')[1]
        if uuid not in by_uuid or stix_object['type'] == 'indicator':
            by_uuid[uuid] = stix_object
    for element in (*event.get('Attribute', []), *event.get('Object', [])):
        for child in element.get('Attribute', []):
            _complete_element(child, by_uuid.get(child['uuid']), from_misp)
        _complete_element(element, by_uuid.get(element['uuid']), from_misp)
    if report is None:
        return event

    date = report.get('published') or report['created']
    event['date'] = date.strftime('%Y-%m-%d')
    author = objects.get(report.get('created_by_ref'), {})
    if author.get('identity_class') == 'organization' and author.get('name'):
        event['Orgc'] = {
            'name': author['name'], 'uuid': author['id'].split('--')[1]
        }
    if report.get('revoked'):
        _add_tags(event, ['stix:revoked="true"'])
    if not from_misp:
        _add_tags(event, _context_tags(report))
        event.setdefault('Attribute', []).extend(
            _reference_attributes(report, event['timestamp'])
        )
    return event
