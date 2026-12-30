#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#    Copyright (C) 2017-2023 CIRCL Computer Incident Response Center Luxembourg
#    Copyright (C) 2017-2023 Christian Studer
#
#    This program is free software: you can redistribute it and/or modify
#    it under the terms of the GNU Affero General Public License as
#    published by the Free Software Foundation, either version 3 of the
#    License, or (at your option) any later version.
#
#    This program is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU Affero General Public License for more details.
#
#    You should have received a copy of the GNU Affero General Public License
#    along with this program.  If not, see <http://www.gnu.org/licenses/>.

import argparse
import json
import sys
import traceback
from pathlib import Path

import importlib
MODULE_TO_DIRECTORY = {
    "misp_stix_converter": "misp-stix",
    "stix2": "cti-python-stix2",
    "stix": "python-stix",
    "cybox": "python-cybox",
    "mixbox": "mixbox",
    "maec": "python-maec"
}
_CURRENT_PATH = Path(__file__).resolve().parent.parent
_CURRENT_PATH_IDX = 0
for module_name, dir_path in MODULE_TO_DIRECTORY.items():
    try:
        importlib.import_module(module_name)
    except ImportError:
        sys.path.insert(_CURRENT_PATH_IDX, str(_CURRENT_PATH / dir_path))
        _CURRENT_PATH_IDX += 1
from misp_stix_converter import (
    ExternalSTIX2toMISPParser, InternalSTIX2toMISPParser, MISP_org_uuid)
from misp_stix_converter.tools import (
    is_stix2_from_misp, load_stix2_content, load_stix2_file)
from stix2misp_events import complete_event, keep_patterns, split_bundle
try:
    from misp_stix_converter import (
        MissingSTIXContentError, STIXInputSizeError, STIXLoadingError)
except ImportError:
    # misp-stix older than 2026.9.8 has no named loading errors; these
    # placeholders never match, so every failure takes the generic path.
    class STIXLoadingError(Exception):
        pass

    class STIXInputSizeError(STIXLoadingError):
        pass

    class MissingSTIXContentError(Exception):
        pass

# What misp-stix accepts for a whole document
MAX_SIZE = 100 * 1024 * 1024


def _get_stix_parser(from_misp, args):
    arguments = {
        'distribution': args.distribution,
        'force_contextual_data': args.force_contextual_data,
        'galaxies_as_tags': args.galaxies_as_tags
    }
    if args.distribution == 4 and args.sharing_group_id is not None:
        arguments['sharing_group_id'] = args.sharing_group_id
    if from_misp:
        return 'InternalSTIX2toMISPParser', arguments
    arguments.update(
        {
            'cluster_distribution': args.cluster_distribution,
            'organisation_uuid': args.org_uuid
        }
    )
    if args.cluster_distribution == 4 and args.cluster_sharing_group_id is not None:
        arguments['cluster_sharing_group_id'] = args.cluster_sharing_group_id
    return 'ExternalSTIX2toMISPParser', arguments


def _handle_return_message(traceback):
    if isinstance(traceback, dict):
        messages = []
        for key, values in traceback.items():
            messages.append(f'- {key}')
            for value in values:
                messages.append(f'  - {value}')
        return '\n '.join(messages)
    return '\n - '.join(traceback)


def _error_message(error: Exception) -> str:
    """What MISP shows for a failed import: the cause in operator terms, and
    the exception class only where the failure is a bug rather than an
    input problem."""
    if isinstance(error, STIXInputSizeError):
        # upstream appends a hint about its `max_size` argument, which is not
        # something a MISP operator can act on
        message = str(error).split(' - raise the `max_size`')[0]
        return f'The STIX 2 document is too large to import: {message}'
    if isinstance(error, STIXLoadingError):
        return f'The STIX 2 document could not be loaded: {error}'
    if isinstance(error, MissingSTIXContentError):
        return f'The STIX 2 document contains nothing to import: {error}'
    if isinstance(error, json.JSONDecodeError):
        return f'The STIX 2 document is not valid JSON: {error}'
    return (
        'Internal error while importing STIX 2 content - '
        f'{type(error).__name__}: {error}'
    )


def _convert(bundle, args: argparse.Namespace):
    to_call, arguments = _get_stix_parser(
        is_stix2_from_misp(bundle.objects), args
    )
    parser = globals()[to_call]()
    parser.load_stix_bundle(bundle)
    parser.parse_stix_bundle(single_event=True, **arguments)
    if args.debug:
        stix_version = getattr(bundle, 'spec_version', '2.1')
        for feature in ('errors', 'warnings'):
            if getattr(parser, feature):
                message = _handle_return_message(getattr(parser, feature))
                print(
                    f'{feature.title()} encountered while importing '
                    f'STIX {stix_version} content:\n {message}',
                    file=sys.stderr
                )
    return parser


def _convert_separately(args: argparse.Namespace):
    if args.input.stat().st_size > MAX_SIZE:
        raise STIXInputSizeError(f'more than {MAX_SIZE >> 20} MB')
    with open(args.input, 'rt', encoding='utf-8') as f:
        content = json.load(f)
    if not isinstance(content, dict) or not content.get('objects') or any(
        not isinstance(stix_object, dict)
        or not isinstance(stix_object.get('id'), str)
        or not isinstance(stix_object.get('type'), str)
        for stix_object in content['objects']
    ):
        raise STIXLoadingError('it is no bundle of objects with id and type')
    stix_version = '2.1'
    events = []
    for report_id, part in split_bundle(content):
        bundle = load_stix2_content(part)
        if not is_stix2_from_misp(bundle.objects):
            loaded_ids = {stix_object['id'] for stix_object in bundle.objects}
            part = keep_patterns(part, loaded_ids)
            if part is not None:
                bundle = load_stix2_content(part)
        stix_version = getattr(bundle, 'spec_version', '2.1')
        parser = _convert(bundle, args)
        events.append(complete_event(
            json.loads(parser.misp_event.to_json()), report_id, bundle.objects,
            isinstance(parser, InternalSTIX2toMISPParser)
        ))
    return stix_version, json.dumps(events)


def _process_stix_file(args: argparse.Namespace):
    try:
        if args.separate_events:
            stix_version, converted = _convert_separately(args)
        else:
            bundle = load_stix2_file(args.input)
            stix_version = getattr(bundle, 'spec_version', '2.1')
            converted = _convert(bundle, args).misp_event.to_json()
        with open(f'{args.input}.out', 'wt', encoding='utf-8') as f:
            f.write(converted)
        print(
            json.dumps(
                {
                    'success': 1,
                    'stix_version': stix_version
                }
            )
        )
    except Exception as e:
        error = _error_message(e)
        print(json.dumps({'error': error}))
        traceback.print_tb(e.__traceback__)
        print(error, file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    argparser = argparse.ArgumentParser(description='Import STIX 2 content to MISP.')
    argparser.add_argument(
        '-i', '--input', required=True, type=Path,
        help='Input file containing STIX 2 content.'
    )
    argparser.add_argument(
        '--org-uuid', default=MISP_org_uuid,
        help='Organisation UUID to use when creating custom Galaxy clusters.'
    )
    argparser.add_argument(
        '--distribution', type=int, default=0,
        help='Distribution level for the resulting MISP Event.'
    )
    argparser.add_argument(
        '--sharing-group-id', type=int,
        help='Sharing group id when the distribution level is 4.'
    )
    argparser.add_argument(
        '--debug', action='store_true',
        help='Display error and warning messages.'
    )
    argparser.add_argument(
        '--force-contextual-data', action='store_true',
        help='Convert contextual STIX objects as contextual MISP objects.'
    )
    argparser.add_argument(
        '--galaxies-as-tags', action='store_true',
        help='Import MISP Galaxies as tag names.'
    )
    argparser.add_argument(
        '--separate-events', action='store_true',
        help='Write a list of events: one per Report or Grouping, and one for what none of them holds.'
    )
    argparser.add_argument(
        '--cluster-distribution', type=int, default=0,
        help='Cluster distribution level for clusters generated from STIX 2.x objects'
    )
    argparser.add_argument(
        '--cluster-sharing-group-id', type=int,
        help='Cluster sharing group id when the cluster distribution level is 4.'
    )
    try:
        args = argparser.parse_args()
    except SystemExit as e:
        print(
            json.dumps(
                {'error': 'Arguments error, please check you provided an input file name'}
            )
        )
        sys.exit(1)

    _process_stix_file(args)
