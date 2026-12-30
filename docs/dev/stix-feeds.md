# STIX and TAXII feeds: what a pull keeps

A feed of the `stix` or `taxii` format becomes these MISP events:

- one event per STIX 2 Report or Grouping, under the uuid of that object;
- one event named `<feed name> feed` for the objects no Report or Grouping
  holds, under a uuid derived from the feed URL;
- a single event for a STIX 1 document.

An event holds what its Report lists in `object_refs`, what those objects
reference, the notes, opinions and sightings about them, the relationships
between them, and what an Indicator in it `indicates`, even if the Report does
not list that.

The conversion is misp-stix's. `app/files/scripts/stix2/stix2misp_events.py`
splits the bundle before it and adds what it leaves out.

## Report or Grouping → event

| STIX | MISP | Kept |
|---|---|---|
| `id` | event uuid | yes |
| `name` | event info | yes |
| `description` | event report | yes |
| `published`, else `created` | event date | yes |
| `modified` | event timestamp; the newest `modified` of the event's objects for third-party content | yes |
| `created_by_ref` | creator organisation, if the identity is an `organization`; also a `misp-galaxy:producer` tag | yes |
| `object_marking_refs` (TLP, statement) | event tags | yes |
| `labels` | event tags | yes |
| `confidence` | `misp:confidence-level` tag | five levels |
| `report_types` | `stix:report-type` tags | yes |
| Grouping `context` | `stix:grouping-context` tag | yes |
| `external_references` | `link`, `vulnerability` or `text` attributes | yes |
| `revoked` | `stix:revoked` tag | yes |
| Notes and Opinions | analyst data of the event | yes |
| `lang`, granular markings | | no |

## Objects → attributes, objects and galaxies

| STIX | MISP | Kept |
|---|---|---|
| Indicator `id` | attribute or object uuid | yes, see below |
| Indicator `pattern` | attribute or object, `to_ids` set | what misp-stix maps |
| Indicator `pattern` that is invalid, uses `LIKE`, or names a file and its folder without a hash | `stix2-pattern` object holding the pattern, as its parts alone would be lost or match something else | yes; STIX 2.0: no |
| Indicator `name` | | no |
| `description` | comment | yes |
| `valid_from`, `valid_until` | first seen, last seen | yes; without `valid_until`, not a `valid_from` equal to `modified` |
| `modified` | attribute timestamp | yes |
| `labels` | attribute tags | yes |
| `confidence`, markings | attribute tags | yes; a marking the event has is not repeated |
| `indicator_types`, `kill_chain_phases` | `stix:indicator-type`, `stix:kill-chain-phase` tags | yes |
| `external_references` | comment | yes |
| `revoked` | `to_ids` unset, `stix:revoked` tag | yes |
| Sighting | sighting with organisation and date | without `count` |
| Note, Opinion | analyst data of the attribute or object | yes |
| Observed Data | attribute or object, `to_ids` unset, first and last seen | yes |
| Malware, Threat Actor, Campaign, Attack Pattern and similar | galaxy cluster with description, synonyms and other meta | yes; a later change does not update the cluster |
| Relationship from an Indicator to one of those | cluster on the attribute | without its type |
| Relationship between two of those | | no |

Indicator metadata reaches the attribute or object carrying the Indicator's own
uuid. A pattern converted into several separate attributes does not get the
parts added by the script (tags, `revoked`, references).

A change reaches MISP even if the source leaves `modified` as it was. What the
source no longer holds stays in MISP.

MISP holds the uuid of an attribute or object only once. If another event has
it already, the copy is saved under a uuid derived from it and the event's.

## Events another MISP exported

| MISP | Kept |
|---|---|
| Event uuid, info, timestamp, creator organisation, tags, galaxies, event reports | yes |
| Uuid of an attribute or object, type, value, comment, tags, timestamp | yes |
| Sightings, object references, attributes inside objects | yes, under new uuids |
| Event date | no, the export has only the publication or last change |
| Threat level, analysis, distribution | no, not exported to STIX |

## Decided by the feed, not by the source

Distribution, publication, the feed's own tags, and the creator organisation
where the source names none.
