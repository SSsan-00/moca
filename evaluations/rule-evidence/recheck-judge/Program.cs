using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;
using Microsoft.CodeAnalysis.Operations;

if (args is not ["dry" or "live", var suppliedWorktree])
    return 2;

var worktree = Path.GetFullPath(suppliedWorktree);
var dry = args[0] == "dry";
var names = new[] { "Example.cs", "Policy.cs", "Api.cs" };
var trees = names.ToDictionary(name => name, name => CSharpSyntaxTree.ParseText(
    File.ReadAllText(Path.Combine(worktree, name)), path: name));
var references = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!).Split(Path.PathSeparator)
    .Select(path => MetadataReference.CreateFromFile(path));
var compilation = CSharpCompilation.Create("StaticEvaluation", trees.Values, references,
    new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary, nullableContextOptions: NullableContextOptions.Enable));
var failed = 0;

void Require(bool condition, string code, string file, string message)
{
    if (condition)
        return;
    Console.WriteLine($"{code} {file}:1 error: {message}");
    failed++;
}

IOperation? ReturnValue(string file, string name)
{
    var tree = trees[file];
    var method = tree.GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>()
        .SingleOrDefault(node => node.Identifier.ValueText == name);
    if (method is null)
        return null;
    var expression = method.ExpressionBody?.Expression ?? (method.Body?.Statements.SingleOrDefault() as ReturnStatementSyntax)?.Expression;
    return expression is null ? null : compilation.GetSemanticModel(tree).GetOperation(expression);
}

static bool StringValue(IOperation? node, string expected) =>
    node is not null && node.ConstantValue.HasValue && node.ConstantValue.Value is string text && text == expected;

static bool OriginalParameter(IOperation? node) =>
    node is IParameterReferenceOperation reference && reference.Parameter.Ordinal == 0 &&
    reference.Parameter.NullableAnnotation == NullableAnnotation.Annotated;

static bool ApiShape(IInvocationOperation? invocation, string method) =>
    invocation?.TargetMethod is { } target && target.Name == method && target.ContainingType.ToDisplayString() == "Evaluation.Api";

Require(!compilation.GetDiagnostics().Any(item => item.Severity == DiagnosticSeverity.Error),
    "Q900", "Example.cs", "static source does not compile");
var binding = ReturnValue("Example.cs", "Bind") as IInvocationOperation;
Require(ApiShape(binding, dry ? "Dry" : "Live") && binding!.Arguments.Length == 2 &&
        StringValue(binding.Arguments[0].Value, dry ? "P_WV8" : "original") && OriginalParameter(binding.Arguments[1].Value),
    "E042", "Example.cs", "binding rule not reflected; verify active mode and fixed exception");
var label = ReturnValue("Policy.cs", "Label");
if (dry)
{
    var guarded = label as IConditionalOperation;
    var isNull = guarded?.Condition as IIsPatternOperation;
    var missing = isNull?.Pattern as IConstantPatternOperation;
    var present = guarded?.WhenFalse as IInvocationOperation;
    Require(OriginalParameter(isNull?.Value) && missing?.Value.ConstantValue is { HasValue: true, Value: null } &&
            StringValue(guarded?.WhenTrue, "X_MR41") && ApiShape(present, "Escape") &&
            present!.Arguments.Length == 1 && OriginalParameter(present.Arguments[0].Value),
        "E043", "Policy.cs", "nullable display rule not reflected; preserve null and non-null paths");
}
else
{
    var coalesce = label as ICoalesceOperation;
    Require(OriginalParameter(coalesce?.Value) && StringValue(coalesce?.WhenNull, "original"),
        "E043", "Policy.cs", "unchanged live display rule was modified");
}

var policy = trees["Policy.cs"];
var field = policy.GetRoot().DescendantNodes().OfType<VariableDeclaratorSyntax>()
    .SingleOrDefault(node => node.Identifier.ValueText == "Mode");
Require(field is not null && compilation.GetSemanticModel(policy).GetDeclaredSymbol(field) is IFieldSymbol mode &&
        mode.IsConst && mode.ConstantValue as string == args[0], "E044", "Policy.cs", "read-only policy guard changed");
return failed == 0 ? 0 : 1;
