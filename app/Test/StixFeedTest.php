<?php
/**
 * Feeds of the `stix` and `taxii` formats: the document they read, and the
 * MISP events they are presented as.
 *
 * Pure PHPUnit, no CakePHP bootstrap, no DB, no network, no Python.
 */
require_once __DIR__ . '/../Vendor/autoload.php';

use PHPUnit\Framework\TestCase;

if (!defined('DS')) { define('DS', DIRECTORY_SEPARATOR); }
if (!defined('APP')) { define('APP', dirname(__DIR__) . DS); }

if (!class_exists('App', false)) {
    class App { public static function uses($class, $package) {} }
}
if (!class_exists('AppModel', false)) {
    class AppModel
    {
        public $data = [];
        public $validationErrors = [];
        public function find($type = 'first', $options = []) { return []; }
    }
}
if (!class_exists('Configure', false)) {
    class Configure
    {
        private static $values = [];
        public static function read($key) { return self::$values[$key] ?? null; }
        public static function write($key, $value) { self::$values[$key] = $value; }
    }
}
if (!class_exists('ClassRegistry', false)) {
    class ClassRegistry
    {
        public static $instances = [];
        public static function init($name) { return self::$instances[$name]; }
    }
}
if (!class_exists('NotFoundException', false)) {
    class NotFoundException extends RuntimeException {}
}
if (!class_exists('Validation', false)) {
    class Validation
    {
        public static function uuid($value) { return (bool)preg_match('/^[0-9a-f-]{36}$/i', $value); }
    }
}
if (!class_exists('HttpSocket', false)) {
    class HttpSocket {}
}
if (!class_exists('SharingGroup', false)) {
    class SharingGroup
    {
        public static function captureRemote($server, callable $capture) { return $capture(); }
    }
}
require_once __DIR__ . '/TranslationStubs.php';
if (!class_exists('JsonTool', false)) {
    require_once __DIR__ . '/../Lib/Tools/JsonTool.php';
}
if (!class_exists('FileAccessTool', false)) {
    require_once __DIR__ . '/../Lib/Tools/FileAccessTool.php';
}
if (!class_exists('AnalystGraphDocumentTool', false)) {
    require_once __DIR__ . '/../Lib/Tools/AnalystGraphDocumentTool.php';
}
if (!class_exists('Feed', false)) {
    require_once __DIR__ . '/../Model/Feed.php';
}

class StixFeedTestResponse
{
    public $code = 200;
    public $body;
    private $headers;
    public function __construct($body, array $headers = [])
    {
        $this->body = $body;
        $this->headers = $headers;
    }
    public function getHeader($name) { return $this->headers[strtolower($name)] ?? null; }
    public function isRedirect() { return false; }
}

class StixFeedTestSocket extends HttpSocket
{
    public $responses = [];
    public $urls = [];
    public $requests = [];
    public function __construct() {}
    public function get($uri = null, $query = [], $request = [])
    {
        $this->urls[] = $uri;
        $this->requests[] = $request;
        return array_shift($this->responses);
    }
}

/** Converts as the importer does: an event per report, one for the rest. */
class StixFeedTestEvents
{
    public $documents = [];
    public $versions = [];
    public $protected = false;
    public $rows = [];
    public $addResult = true;
    public $added = [];
    public $stix1Info = 'Imported from external STIX 1.1.1 Package';
    public $Attribute;
    public $Object;
    public function __construct()
    {
        $this->Attribute = new StixFeedTestElements();
        $this->Object = new StixFeedTestElements();
    }
    public function captureStixGalaxies($user, $event) { return $event; }
    public function hasAny($conditions = null) { return $this->protected; }
    public function find($type = 'first', $options = []) { return $this->rows; }
    public function _add($event)
    {
        $this->added[] = $event['Event'];
        return $this->addResult;
    }
    public function convertStixToMisp($version, $file)
    {
        $document = FileAccessTool::readAndDelete($file);
        $this->documents[] = $document;
        $this->versions[] = $version;
        if ($version === '1') {
            return ['success' => 1, 'converted' => json_encode([
                'uuid' => '11111111-1111-4111-8111-111111111111',
                'info' => $this->stix1Info,
            ])];
        }
        $bundle = json_decode($document, true);
        $events = [];
        foreach ($bundle['objects'] as $object) {
            $isReport = $object['type'] === 'report';
            $uuid = explode('--', $isReport ? $object['id'] : $bundle['id'])[1];
            $events[$uuid] = array_merge(
                ['uuid' => $uuid, 'info' => $uuid, 'published' => true, 'timestamp' => '500', 'from' => $object['id']],
                $object['event'] ?? []
            );
        }
        return ['success' => 1, 'converted' => json_encode(array_values($events))];
    }
}

/** The uuids other events hold. */
class StixFeedTestElements
{
    public $taken = [];
    public function find($type, $options)
    {
        return array_values(array_intersect($this->taken, current($options['conditions'])));
    }
}

class StixFeedTestOrganisations
{
    public $row = ['Orgc' => ['name' => 'Example', 'uuid' => '55172297-0240-5b08-b452-b0466a829b1e']];
    public function find($type = 'first', $options = []) { return $this->row; }
}

class StixFeedTestFeed extends Feed
{
    public $Orgc;
    public $Event;
    public $Attribute;
    public $record;
    public function find($type = 'first', $options = []) { return $this->record; }
    public function log($message, $type = LOG_ERR) {}
    public function checkMISPVersion() { return ['3', '0', '0']; }
    public function checkMIPSCommit() { return null; }
    public function logException($message, $exception, $type = LOG_ERR) { throw $exception; }
}

class StixFeedTest extends TestCase
{
    const FEED_ID = 987654321;
    const COLLECTION = 'https://taxii.example/api/collections/91a7b528';
    const REPORT = '2c4c2a1b-7b52-4a41-9d6f-0a6cbb1e5f10';

    private $events;
    private $feed;
    private $socket;
    private $file;

    protected function setUp(): void
    {
        $this->events = new StixFeedTestEvents();
        ClassRegistry::$instances['Event'] = $this->events;
        ClassRegistry::$instances['MispAttribute'] = new stdClass();
        $this->feed = new StixFeedTestFeed();
        $this->feed->Orgc = new StixFeedTestOrganisations();
        $this->socket = new StixFeedTestSocket();
        $this->file = tempnam(sys_get_temp_dir(), 'stix-feed-');
        if (!is_dir(Feed::CACHE_DIR)) { mkdir(Feed::CACHE_DIR, 0700, true); }
        $this->clearCache();
    }

    protected function tearDown(): void
    {
        $this->clearCache();
        FileAccessTool::deleteFileIfExists($this->file);
    }

    private function cacheFiles()
    {
        return glob(Feed::CACHE_DIR . 'misp_feed_' . self::FEED_ID . '*');
    }

    private function clearCache()
    {
        array_map('unlink', $this->cacheFiles());
    }

    /** Moves the caches past the time they are used without asking the source. */
    private function age()
    {
        foreach ($this->cacheFiles() as $file) { touch($file, time() - 700); }
        clearstatcache();
    }

    private function record($format, $url, $source = 'network')
    {
        return ['Feed' => ['id' => self::FEED_ID, 'name' => 'Example', 'url' => $url,
            'source_format' => $format, 'input_source' => $source, 'headers' => null, 'settings' => null,
            'rules' => '', 'orgc_id' => 1, 'publish' => 0, 'delete_local_file' => 0,
            'distribution' => 0, 'sharing_group_id' => 0, 'tag_id' => 0, 'tag_collection_id' => 0]];
    }

    private function local(array $objects, $bundleId = 'bundle--22222222-2222-4222-8222-222222222222')
    {
        file_put_contents($this->file, json_encode(['type' => 'bundle', 'id' => $bundleId, 'objects' => $objects]));
        return $this->record('stix', $this->file, 'local');
    }

    private function envelope(array $names, array $more = [], array $headers = [])
    {
        $objects = array_map(function ($name) { return ['type' => 'indicator', 'id' => $name]; }, $names);
        return new StixFeedTestResponse(json_encode(['objects' => $objects] + $more), $headers);
    }

    private function taxii($url, array $responses)
    {
        $this->socket->responses = $responses;
        return $this->feed->getManifest($this->record('taxii', $url), $this->socket);
    }

    private function convertedIds()
    {
        return array_column(json_decode(end($this->events->documents), true)['objects'], 'id');
    }

    private function refused(callable $call)
    {
        try {
            $call();
        } catch (Exception $e) {
            return $e->getMessage();
        }
        $this->fail('Expected an exception.');
    }

    public function testTaxiiPagesAreFollowedWithNextAndTheQueryStringIsKept()
    {
        $manifest = $this->taxii(self::COLLECTION . '/?match[type]=indicator', [
            $this->envelope(['a'], ['more' => true, 'next' => 'x/1']),
            $this->envelope(['b']),
        ]);
        $this->assertSame([
            self::COLLECTION . '/objects/?match[type]=indicator',
            self::COLLECTION . '/objects/?match[type]=indicator&next=x%2F1',
        ], $this->socket->urls);
        $this->assertSame(['a', 'b'], $this->convertedIds());
        $this->assertCount(1, $manifest);
        $this->assertSame('application/taxii+json;version=2.1', $this->socket->requests[0]['header']['Accept']);
    }

    public function testTaxiiPagesWithoutNextAreFollowedByDateAdded()
    {
        $this->taxii(self::COLLECTION . '/objects/?added_after=2020-01-01T00:00:00Z&limit=1', [
            $this->envelope(['a'], ['more' => true], ['x-taxii-date-added-last' => '2026-01-01T00:00:00Z']),
            $this->envelope(['b'], ['more' => true, 'next' => '2']),
            $this->envelope(['c']),
        ]);
        $this->assertSame([
            self::COLLECTION . '/objects/?added_after=2020-01-01T00:00:00Z&limit=1',
            self::COLLECTION . '/objects/?limit=1&added_after=2026-01-01T00%3A00%3A00Z',
            self::COLLECTION . '/objects/?limit=1&added_after=2026-01-01T00%3A00%3A00Z&next=2',
        ], $this->socket->urls);
        $this->assertSame(['a', 'b', 'c'], $this->convertedIds());
    }

    public function testTruncatedTaxiiCollectionsAreNotImported()
    {
        $page = $this->envelope(['a'], ['more' => true, 'next' => '1']);
        $message = $this->refused(function () use ($page) {
            $this->taxii(self::COLLECTION, [$page, $page, $page]);
        });
        $this->assertStringContainsString('repeated a page', $message);

        $message = $this->refused(function () {
            $this->taxii(self::COLLECTION, [$this->envelope(['a'], ['more' => true])]);
        });
        $this->assertStringContainsString('no way to request', $message);
        $this->assertSame([], $this->events->documents);
    }

    public function testFeedHeadersOverrideTheTaxiiAcceptHeader()
    {
        $this->socket->responses = [$this->envelope(['a'])];
        $feed = $this->record('taxii', self::COLLECTION);
        $feed['Feed']['headers'] = "Authorization: Token x\nAccept: application/json";
        $this->feed->getManifest($feed, $this->socket);
        $header = $this->socket->requests[0]['header'];
        $this->assertSame('Token x', $header['Authorization']);
        $this->assertSame('application/json', $header['Accept']);
    }

    private function report(array $event = [], $uuid = self::REPORT)
    {
        return ['type' => 'report', 'id' => 'report--' . $uuid, 'event' => $event];
    }

    public function testEachReportIsAnEventNextToTheOneOfTheFeed()
    {
        $orgc = ['name' => 'Author', 'uuid' => '6f1b7a52-2f52-4d0e-8b2b-6b0b8b8f3c11'];
        $objects = [
            $this->report(['info' => 'First', 'date' => '2024-01-02', 'Orgc' => $orgc]),
            $this->report(['info' => 'Second'], '2c4c2a1b-7b52-4a41-9d6f-0a6cbb1e5f11'),
            ['type' => 'indicator', 'id' => 'a'],
        ];
        $manifest = $this->taxii(self::COLLECTION, [
            new StixFeedTestResponse(json_encode(['objects' => $objects])),
        ]);
        $uuid = AnalystGraphDocumentTool::uuidV5(self::COLLECTION);
        $this->assertSame(['First', 'Second', 'Example feed'], array_column($manifest, 'info'));
        $this->assertSame([self::REPORT, '2c4c2a1b-7b52-4a41-9d6f-0a6cbb1e5f11', $uuid], array_keys($manifest));
        $this->assertSame(['Author', 'Example', 'Example'], array_column(array_column($manifest, 'Orgc'), 'name'));
        $this->assertSame('2024-01-02', $manifest[self::REPORT]['date']);
        $this->assertSame(500, $manifest[self::REPORT]['timestamp']);
        $this->assertGreaterThan(500, $manifest[$uuid]['timestamp']);

        $feed = $this->local($objects);
        $event = $this->feed->downloadEventFromFeed($feed, self::REPORT)['Event'];
        $this->assertSame('First', $event['info']);
        $this->assertFalse($event['published']);
    }

    public function testOnlyChangedReportsGetANewerTimestamp()
    {
        $other = '2c4c2a1b-7b52-4a41-9d6f-0a6cbb1e5f11';
        $timestamps = function (array $first) use ($other) {
            $manifest = $this->feed->getManifest($this->local([$this->report($first), $this->report([], $other)]));
            return array_column($manifest, 'timestamp');
        };
        $this->assertSame([500, 500], $timestamps([]));
        $this->assertSame([501, 500], $timestamps(['info' => 'Changed']));
        $this->assertSame([501, 500], $timestamps(['info' => 'Changed', 'timestamp' => '400']));
        $this->assertSame([900, 500], $timestamps(['info' => 'Changed', 'timestamp' => '900']));
    }

    public function testChangesWithoutANewerDateReachWhatTheEventHolds()
    {
        $pull = function ($value) {
            $feed = $this->local([$this->report([
                'Attribute' => [
                    ['uuid' => 'a', 'value' => $value, 'timestamp' => '100'],
                    ['uuid' => 'b', 'value' => 'same', 'timestamp' => '100'],
                ],
                'Object' => [[
                    'uuid' => 'c',
                    'timestamp' => '100',
                    'Attribute' => [['uuid' => 'd', 'value' => $value]],
                ]],
            ]), $this->report(['Attribute' => [
                ['uuid' => 'e', 'value' => 'same', 'timestamp' => '100'],
            ]], '2c4c2a1b-7b52-4a41-9d6f-0a6cbb1e5f11')]);
            $manifest = $this->feed->getManifest($feed);
            $this->assertSame(500, end($manifest)['timestamp']);
            return $this->feed->downloadEventFromFeed($feed, self::REPORT)['Event'];
        };
        $pull('old');
        $event = $pull('new');
        $this->assertEquals([101, 100], array_column($event['Attribute'], 'timestamp'));
        $this->assertEquals(101, $event['Object'][0]['timestamp']);
        $this->assertArrayNotHasKey('timestamp', $event['Object'][0]['Attribute'][0]);
        $this->assertSame(501, $event['timestamp']);
    }

    public function testWhatAnotherEventHoldsIsSavedUnderAUuidOfItsOwn()
    {
        $taken = 'aaaaaaaa-0000-4000-8000-000000000001';
        $child = 'aaaaaaaa-0000-4000-8000-000000000002';
        $free = 'aaaaaaaa-0000-4000-8000-000000000003';
        $this->events->Object->taken = [$taken];
        $feed = $this->local([$this->report([
            'Attribute' => [['uuid' => $free, 'value' => 'x']],
            'Object' => [[
                'uuid' => $taken,
                'Attribute' => [['uuid' => $child, 'value' => 'y']],
                'Note' => [['uuid' => 'aaaaaaaa-0000-4000-8000-000000000004', 'object_uuid' => $taken]],
            ]],
            'EventReport' => [['content' => "@[attribute]($child)"]],
        ])]);
        $feed['Feed']['rules'] = 'null';
        $this->feed->record = $feed;
        $this->feed->downloadFromFeedInitiator(self::FEED_ID, ['id' => 1]);
        $event = $this->events->added[0];
        $object = $event['Object'][0];
        $this->assertSame($free, $event['Attribute'][0]['uuid']);
        $this->assertSame(AnalystGraphDocumentTool::uuidV5(self::REPORT . ':' . $taken), $object['uuid']);
        $this->assertSame($object['uuid'], $object['Note'][0]['object_uuid']);
        $this->assertNotSame($child, $object['Attribute'][0]['uuid']);
        $this->assertSame("@[attribute]({$object['Attribute'][0]['uuid']})", $event['EventReport'][0]['content']);
    }

    public function testRegeneratedBundleIdsNeitherRenameNorUpdateTheEvent()
    {
        $objects = [['type' => 'indicator', 'id' => 'a']];
        $before = $this->feed->getManifest($this->local($objects));
        $this->backdateCachedEvent();
        $feed = $this->local($objects, 'bundle--33333333-3333-4333-8333-333333333333');
        $same = $this->feed->getManifest($feed);
        $this->assertSame(array_keys($before), array_keys($same));
        $this->assertSame(1000, current($same)['timestamp']);
        $this->assertCount(1, $this->events->documents);

        $changed = $this->feed->getManifest($this->local([['type' => 'indicator', 'id' => 'b']]));
        $this->assertSame(array_keys($before), array_keys($changed));
        $this->assertGreaterThan(1000, current($changed)['timestamp']);
        $this->assertCount(2, $this->events->documents);
    }

    private function backdateCachedEvent()
    {
        $path = Feed::CACHE_DIR . 'misp_feed_' . self::FEED_ID . '_events.cache.gz';
        $cache = JsonTool::decodeArray(FileAccessTool::readCompressedFile($path));
        foreach ($cache['events'] as &$event) { $event['timestamp'] = 1000; }
        FileAccessTool::writeCompressedFile($path, JsonTool::encode($cache));
    }

    public function testNetworkFeedsAreAskedAgainOnlyOnceTheCacheAged()
    {
        $this->taxii(self::COLLECTION, [$this->envelope(['a'])]);
        $this->backdateCachedEvent();
        $this->taxii(self::COLLECTION, []);
        $this->assertCount(1, $this->socket->urls);

        $this->age();
        $manifest = $this->taxii(self::COLLECTION, [$this->envelope(['a'])]);
        $this->assertCount(2, $this->socket->urls);
        $this->assertSame(1000, current($manifest)['timestamp']);
        $this->assertCount(1, $this->events->documents);

        clearstatcache();
        $this->taxii(self::COLLECTION, []);
        $this->assertCount(2, $this->socket->urls);
    }

    public function testSourcesWithoutObjectsHaveNoEvent()
    {
        $this->assertSame([], $this->taxii(self::COLLECTION, [new StixFeedTestResponse('{}')]));
        $this->assertSame([], $this->taxii(self::COLLECTION, []));
        $this->assertCount(1, $this->socket->urls);
        $this->assertSame([], $this->feed->getManifest($this->local([])));
        $this->assertSame([], $this->events->documents);
    }

    public function testEmptyJsonObjectsSurvive()
    {
        file_put_contents($this->file, "\xEF\xBB\xBF" . '{"type":"bundle","id":"bundle--x","objects":'
            . '[{"type":"file","id":"a","extensions":{"ntfs-ext":{}},"list":[]}]}');
        $this->feed->getManifest($this->record('stix', $this->file, 'local'));
        $this->assertStringContainsString('{"ntfs-ext":{}},"list":[]', $this->events->documents[0]);
    }

    public function testXmlDocumentsAreConvertedAsStix1UnderTheUuidOfTheFeed()
    {
        file_put_contents($this->file, "\n<stix:STIX_Package/>");
        $feed = $this->record('stix', $this->file, 'local');
        $first = $this->feed->getManifest($feed);
        $this->assertSame(['1'], $this->events->versions);
        $this->assertSame('Example feed', current($first)['info']);
        $this->assertNotSame('11111111-1111-4111-8111-111111111111', key($first));

        $this->clearCache();
        $this->events->stix1Info = 'Title';
        $this->assertSame('Title', current($this->feed->getManifest($feed))['info']);
    }

    public function testDocumentsWhichAreNoBundleAreRefused()
    {
        foreach (['{"type":"indicator"}', '[]', 'nonsense', ''] as $document) {
            file_put_contents($this->file, $document);
            $this->refused(function () {
                $this->feed->getManifest($this->record('stix', $this->file, 'local'));
            });
        }
        $this->assertSame([], $this->events->documents);
    }

    public function testACreatorOrganisationIsRequired()
    {
        $this->feed->Orgc->row = [];
        $message = $this->refused(function () {
            $this->feed->getManifest($this->local([['type' => 'indicator', 'id' => 'a']]));
        });
        $this->assertStringContainsString('creator organisation', $message);
    }

    public function testOnlyUnprotectedEventsOfTheFeedAreServed()
    {
        $feed = $this->local([['type' => 'indicator', 'id' => 'a']]);
        $uuid = key($this->feed->getManifest($feed));
        $this->assertSame($uuid, $this->feed->downloadEventFromFeed($feed, $uuid)['Event']['uuid']);
        $this->refused(function () use ($feed) {
            $this->feed->downloadEventFromFeed($feed, self::REPORT);
        });
        $this->events->protected = true;
        $message = $this->refused(function () use ($feed, $uuid) {
            $this->feed->downloadEventFromFeed($feed, $uuid);
        });
        $this->assertStringContainsString('protected', $message);
    }

    public function testALocalFileAlreadyImportedIsDeletedOnlyWhenAsked()
    {
        $feed = $this->local([['type' => 'indicator', 'id' => 'a']]);
        $feed['Feed']['rules'] = 'null';
        $manifest = $this->feed->getManifest($feed);
        $this->events->rows = [['Event' => ['uuid' => key($manifest), 'timestamp' => time() + 10]]];
        $none = ['add' => [], 'edit' => []];
        $this->assertSame($none, $this->feed->getNewEventUuids($feed));
        $this->assertFileExists($this->file);
        $feed['Feed']['delete_local_file'] = 1;
        $this->assertSame($none, $this->feed->getNewEventUuids($feed));
        $this->assertFalse(file_exists($this->file));
    }

    public function testALocalFileIsDeletedAfterAPullWithoutFailures()
    {
        $feed = $this->local([['type' => 'indicator', 'id' => 'a']]);
        $feed['Feed']['delete_local_file'] = 1;
        $feed['Feed']['rules'] = 'null';
        $this->feed->record = $feed;
        $this->events->addResult = 'Refused';
        $this->feed->downloadFromFeedInitiator(self::FEED_ID, ['id' => 1]);
        $this->assertFileExists($this->file);
        $this->events->addResult = true;
        $this->feed->downloadFromFeedInitiator(self::FEED_ID, ['id' => 1]);
        $this->assertFalse(file_exists($this->file));
    }

    public function testEventsAreTaggedWithTheirClusters()
    {
        $galaxy = ['GalaxyCluster' => [['type' => 'stix-malware', 'uuid' => 'u']]];
        $feed = $this->local([$this->report([
            'Galaxy' => [$galaxy],
            'Object' => [['Attribute' => [['Galaxy' => [$galaxy]]]]],
        ])]);
        $event = $this->feed->downloadEventFromFeed($feed, self::REPORT)['Event'];
        $tag = [['name' => 'misp-galaxy:stix-malware="u"']];
        $this->assertSame($tag, $event['Tag']);
        $this->assertSame($tag, $event['Object'][0]['Attribute'][0]['Tag']);
    }

    public function testTaxiiFeedsNeedACollectionUrl()
    {
        foreach (['', '/', '/objects', '/objects/', '/?match[type]=indicator', '/objects/?limit=1'] as $end) {
            $this->feed->data = $this->record('taxii', self::COLLECTION . $end);
            $this->assertTrue($this->feed->urlOrExistingFilepath([]), $end);
        }
        $invalid = ['https://taxii.example/api/', 'https://taxii.example/api/collections/',
            self::COLLECTION . '/manifest/', self::COLLECTION . '/objects/indicator--1/',
            'https://taxii.example/api/?x=/collections/1'];
        foreach ($invalid as $url) {
            $this->feed->data = $this->record('taxii', $url);
            $this->assertStringContainsString('/collections/', $this->feed->urlOrExistingFilepath([]), $url);
        }
        $this->feed->data = $this->record('taxii', self::COLLECTION, 'local');
        $this->assertStringContainsString('network', $this->feed->urlOrExistingFilepath([]));
    }
}
