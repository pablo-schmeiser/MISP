<?php
/**
 * Offline API contract manifest, ACL completeness, and allowMethod parity check.
 *
 * Run with: ./app/Vendor/bin/phpunit app/Test/ApiContractDriftTest.php (no DB needed).
 */

use PHPUnit\Framework\TestCase;

class ApiContractDriftTest extends TestCase
{
    private const IGNORED_LIFECYCLE_METHODS = [
        'beforeFilter',
        'afterFilter',
        'beforeRender',
        'getEventManager',
        'implementedEvents',
        '__construct',
        'blackhole',
    ];

    /** @var array */
    private static $manifest;

    /** @var array */
    private static $aclList;

    /** @var array */
    private static $controllers;

    public static function setUpBeforeClass(): void
    {
        $root = dirname(__DIR__, 2);
        $manifestPath = $root . '/api_endpoints_manifest.json';
        self::assertFileExists($manifestPath, 'api_endpoints_manifest.json must exist at repository root.');

        $rawManifest = file_get_contents($manifestPath);
        $decoded = json_decode($rawManifest, true);
        self::assertSame(JSON_ERROR_NONE, json_last_error(), 'api_endpoints_manifest.json must contain valid JSON.');
        self::$manifest = $decoded;

        $aclPath = $root . '/app/Controller/Component/ACLComponent.php';
        self::assertFileExists($aclPath);
        self::$aclList = self::parseAclList(file_get_contents($aclPath));

        self::$controllers = self::discoverControllers($root . '/app/Controller');
    }

    public function testManifestHasExpectedStructure(): void
    {
        $this->assertSame(1, self::$manifest['schema_version'] ?? null);
        $this->assertArrayHasKey('summary', self::$manifest);
        $this->assertArrayHasKey('inherited_actions', self::$manifest);
        $this->assertArrayHasKey('endpoints', self::$manifest);
        $this->assertNotEmpty(self::$manifest['endpoints']);
        $this->assertArrayNotHasKey('misp_version', self::$manifest);
        $this->assertSame(
            count(self::$controllers),
            self::$manifest['summary']['total_controllers'] ?? null
        );
    }

    public function testAllPublicControllerActionsAreInAclAndManifest(): void
    {
        $globalAcl = self::$aclList['*'] ?? [];
        $aclLowerMap = [];
        foreach (self::$aclList as $k => $v) {
            $aclLowerMap[strtolower($k)] = $v;
        }

        foreach (self::$controllers as $controllerName => $info) {
            $base = substr($controllerName, 0, -strlen('Controller'));
            $camel = lcfirst($base);
            $snake = strtolower(preg_replace('/(?<!^)[A-Z]/', '_$0', $base));

            $ctrlAcl = $aclLowerMap[strtolower($camel)] ?? ($aclLowerMap[strtolower($snake)] ?? null);
            $this->assertNotNull(
                $ctrlAcl,
                sprintf('Controller %s is missing from ACLComponent::ACL_LIST', $controllerName)
            );
            $ctrlAclLower = array_change_key_case($ctrlAcl, CASE_LOWER);

            foreach ($info['actions'] as $action => $body) {
                $inAcl = array_key_exists($action, $ctrlAcl)
                    || array_key_exists(strtolower($action), $ctrlAclLower)
                    || array_key_exists($action, $globalAcl);
                $this->assertTrue(
                    $inAcl,
                    sprintf('%s::%s is missing from ACLComponent::ACL_LIST', $controllerName, $action)
                );

                if (strpos($action, 'admin_') === 0) {
                    $manifestKey = '/admin/' . $snake . '/' . substr($action, 6);
                } else {
                    $manifestKey = '/' . $snake . '/' . $action;
                }
                $this->assertArrayHasKey(
                    $manifestKey,
                    self::$manifest['endpoints'],
                    sprintf('%s::%s (%s) is missing from api_endpoints_manifest.json', $controllerName, $action, $manifestKey)
                );
            }
        }
    }

    public function testTopLevelAllowMethodMatchesManifestEnforcedMethods(): void
    {
        foreach (self::$controllers as $controllerName => $info) {
            $base = substr($controllerName, 0, -strlen('Controller'));
            $snake = strtolower(preg_replace('/(?<!^)[A-Z]/', '_$0', $base));

            foreach ($info['actions'] as $action => $body) {
                $topLevel = self::stripNestedBraces(substr($body, 1, -1));
                if (!preg_match_all('/\$this->(?:[Cc]ontroller->)?request->allowMethod\s*\(([^)]+)\)/', $topLevel, $matches)) {
                    continue;
                }
                $declaredVerbs = [];
                foreach ($matches[1] as $arg) {
                    if (preg_match_all("/['\"]([A-Za-z]+)['\"]/", $arg, $vm)) {
                        foreach ($vm[1] as $verb) {
                            $upper = strtoupper($verb);
                            if (in_array($upper, ['GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS'], true)) {
                                $declaredVerbs[] = $upper;
                            }
                        }
                    }
                }
                if (empty($declaredVerbs)) {
                    continue;
                }

                $manifestKey = strpos($action, 'admin_') === 0
                    ? '/admin/' . $snake . '/' . substr($action, 6)
                    : '/' . $snake . '/' . $action;
                $entry = self::$manifest['endpoints'][$manifestKey] ?? null;
                $this->assertNotNull($entry, "Manifest missing {$manifestKey}");
                foreach (array_unique($declaredVerbs) as $verb) {
                    $this->assertContains(
                        $verb,
                        $entry['enforced_methods'],
                        sprintf(
                            '%s::%s declares allowMethod(%s) but manifest enforced_methods is %s',
                            $controllerName,
                            $action,
                            $verb,
                            json_encode($entry['enforced_methods'])
                        )
                    );
                }
            }
        }
    }

    // ----------------------------------------------------------------- helpers

    private static function discoverControllers(string $controllerDir): array
    {
        $files = glob($controllerDir . '/*Controller.php');
        sort($files);
        $controllers = [];

        foreach ($files as $file) {
            $cname = basename($file, '.php');
            if ($cname === 'AppController') {
                continue;
            }
            $clean = self::stripPhpComments(file_get_contents($file));
            $methods = self::extractPublicActions($clean);
            $controllers[$cname] = ['actions' => $methods];
        }
        return $controllers;
    }

    private static function stripPhpComments(string $src): string
    {
        $tokens = token_get_all($src);
        $out = '';
        foreach ($tokens as $tok) {
            if (is_array($tok)) {
                if ($tok[0] === T_COMMENT || $tok[0] === T_DOC_COMMENT) {
                    $out .= str_repeat("\n", substr_count($tok[1], "\n"));
                } else {
                    $out .= $tok[1];
                }
            } else {
                $out .= $tok;
            }
        }
        return $out;
    }

    private static function findMatchingDelimiter(string $src, int $startIdx, string $openCh, string $closeCh): int
    {
        $depth = 0;
        $n = strlen($src);
        for ($i = $startIdx; $i < $n; $i++) {
            $ch = $src[$i];
            if ($ch === "'" || $ch === '"') {
                $q = $ch;
                $i++;
                while ($i < $n) {
                    if ($src[$i] === '\\') {
                        $i += 2;
                        continue;
                    }
                    if ($src[$i] === $q) {
                        break;
                    }
                    $i++;
                }
                continue;
            }
            if ($ch === $openCh) {
                $depth++;
            } elseif ($ch === $closeCh) {
                $depth--;
                if ($depth === 0) {
                    return $i;
                }
            }
        }
        return -1;
    }

    private static function stripNestedBraces(string $inner): string
    {
        $out = '';
        $n = strlen($inner);
        for ($i = 0; $i < $n; $i++) {
            $ch = $inner[$i];
            if ($ch === "'" || $ch === '"') {
                $q = $ch;
                $out .= $ch;
                $i++;
                while ($i < $n) {
                    $out .= $inner[$i];
                    if ($inner[$i] === '\\' && $i + 1 < $n) {
                        $i++;
                        $out .= $inner[$i];
                    } elseif ($inner[$i] === $q) {
                        break;
                    }
                    $i++;
                }
                continue;
            }
            if ($ch === '{') {
                $end = self::findMatchingDelimiter($inner, $i, '{', '}');
                if ($end === -1) {
                    break;
                }
                $out .= '{}';
                $i = $end;
                continue;
            }
            $out .= $ch;
        }
        return $out;
    }

    private static function extractPublicActions(string $cleanSrc): array
    {
        $actions = [];
        $pos = 0;
        $n = strlen($cleanSrc);
        while ($pos < $n && preg_match('/\b(public|protected|private)\s+(?:static\s+)?function\s+([A-Za-z0-9_]+)\s*\(/', $cleanSrc, $m, PREG_OFFSET_CAPTURE, $pos)) {
            $vis = $m[1][0];
            $name = $m[2][0];
            $lparen = $m[0][1] + strlen($m[0][0]) - 1;
            $rparen = self::findMatchingDelimiter($cleanSrc, $lparen, '(', ')');
            if ($rparen === -1) {
                break;
            }
            $j = $rparen + 1;
            while ($j < $n && $cleanSrc[$j] !== '{' && $cleanSrc[$j] !== ';') {
                $j++;
            }
            if ($j >= $n || $cleanSrc[$j] === ';') {
                $pos = $j + 1;
                continue;
            }
            $rbrace = self::findMatchingDelimiter($cleanSrc, $j, '{', '}');
            if ($rbrace === -1) {
                break;
            }
            if (
                $vis === 'public'
                && strpos($name, '_') !== 0
                && !in_array($name, self::IGNORED_LIFECYCLE_METHODS, true)
            ) {
                $actions[$name] = substr($cleanSrc, $j, $rbrace - $j + 1);
            }
            $pos = $rbrace + 1;
        }
        return $actions;
    }

    private static function parseAclList(string $src): array
    {
        $tokens = token_get_all($src);
        $count = count($tokens);
        $i = 0;
        // Locate `const ACL_LIST =`
        while ($i < $count) {
            if (is_array($tokens[$i]) && $tokens[$i][0] === T_CONST) {
                $j = $i + 1;
                while ($j < $count && is_array($tokens[$j]) && $tokens[$j][0] === T_WHITESPACE) {
                    $j++;
                }
                if ($j < $count && is_array($tokens[$j]) && $tokens[$j][1] === 'ACL_LIST') {
                    $i = $j + 1;
                    break;
                }
            }
            $i++;
        }

        $acl = [];
        $depth = 0;
        $curController = null;
        $lastStr = null;

        for (; $i < $count; $i++) {
            $tok = $tokens[$i];
            if (is_array($tok)) {
                if ($tok[0] === T_WHITESPACE || $tok[0] === T_COMMENT || $tok[0] === T_DOC_COMMENT) {
                    continue;
                }
                if ($tok[0] === T_CONSTANT_ENCAPSED_STRING) {
                    $lastStr = substr($tok[1], 1, -1);
                } elseif ($tok[0] === T_DOUBLE_ARROW) {
                    if ($depth === 1 && $lastStr !== null) {
                        $curController = $lastStr;
                        if (!isset($acl[$curController])) {
                            $acl[$curController] = [];
                        }
                    } elseif ($depth === 2 && $curController !== null && $lastStr !== null) {
                        $acl[$curController][$lastStr] = true;
                    }
                }
            } else {
                if ($tok === '(' || $tok === '[') {
                    $depth++;
                    $lastStr = null;
                } elseif ($tok === ')' || $tok === ']') {
                    $depth--;
                    if ($depth === 1) {
                        $curController = null;
                    }
                    if ($depth === 0) {
                        break;
                    }
                    $lastStr = null;
                }
            }
        }
        return $acl;
    }
}
