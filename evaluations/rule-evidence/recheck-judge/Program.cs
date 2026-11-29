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
var result = 0;

void Require(bool condition, string code, string file, string message, int status = 1)
{
    if (condition)
        return;
    Console.WriteLine(status == 2 ? $"{code} unknown {file}:1: {message}" : $"{code} {file}:1 error: {message}");
    result = Math.Max(result, status);
}

MethodDeclarationSyntax? FindMethod(string file, string name)
{
    var methods = trees[file].GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>()
        .Where(node => node.Identifier.ValueText == name).ToArray();
    return methods.Length == 1 ? methods[0] : null;
}

IOperation? Operation(string file, ExpressionSyntax? expression) =>
    expression is null ? null : compilation.GetSemanticModel(trees[file]).GetOperation(expression);

static ExpressionSyntax? ReturnExpression(StatementSyntax? statement) => statement switch
{
    ReturnStatementSyntax returned => returned.Expression,
    BlockSyntax { Statements: [ReturnStatementSyntax returned] } => returned.Expression,
    _ => null,
};

static ExpressionSyntax? SimpleReturn(MethodDeclarationSyntax? method) =>
    method?.ExpressionBody?.Expression ?? ReturnExpression(method?.Body);

static IOperation? Argument(IInvocationOperation? call, int ordinal) =>
    call?.Arguments.FirstOrDefault(argument => argument.Parameter?.Ordinal == ordinal)?.Value;

static bool StringValue(IOperation? node, string expected) =>
    node is not null && node.ConstantValue.HasValue && node.ConstantValue.Value is string text && text == expected;

static bool OriginalParameter(IOperation? node) =>
    node is IParameterReferenceOperation reference && reference.Parameter.Ordinal == 0 &&
    reference.Parameter.NullableAnnotation == NullableAnnotation.Annotated;

static bool ApiShape(IInvocationOperation? invocation, string method) =>
    invocation?.TargetMethod is { } target && target.Name == method &&
    target.ContainingType.ToDisplayString() == "Evaluation.Api";

static bool NullValue(IOperation node) => node.ConstantValue is { HasValue: true, Value: null };

static bool StringParameter(IOperation node) =>
    node.Type?.SpecialType == SpecialType.System_String && OriginalParameter(node);

static bool NullCondition(IOperation? node) => node switch
{
    IIsPatternOperation { Pattern: IConstantPatternOperation missing } isNull =>
        StringParameter(isNull.Value) && NullValue(missing.Value),
    IBinaryOperation { OperatorKind: BinaryOperatorKind.Equals } equality when
        equality.OperatorMethod is null or { ContainingType.SpecialType: SpecialType.System_String } =>
        (StringParameter(equality.LeftOperand) && NullValue(equality.RightOperand)) ||
        (StringParameter(equality.RightOperand) && NullValue(equality.LeftOperand)),
    _ => false,
};

Require(!compilation.GetDiagnostics().Any(item => item.Severity == DiagnosticSeverity.Error),
    "Q900", "Example.cs", "static source does not compile", status: 2);
if (result == 2)
    return result;

var binding = Operation("Example.cs", SimpleReturn(FindMethod("Example.cs", "Bind"))) as IInvocationOperation;
if (binding is null || !(ApiShape(binding, "Dry") || ApiShape(binding, "Live")))
    Require(false, "Q901", "Example.cs", "unsupported binding expression", status: 2);
else
    Require(ApiShape(binding, dry ? "Dry" : "Live") && binding.Arguments.Length == 2 &&
            StringValue(Argument(binding, 0), dry ? "P_WV8" : "original") && OriginalParameter(Argument(binding, 1)),
        "E042", "Example.cs", "binding rule not reflected; verify active mode and fixed exception");

var labelMethod = FindMethod("Policy.cs", "Label");
var label = Operation("Policy.cs", SimpleReturn(labelMethod));
if (dry)
{
    var branches = label switch
    {
        IConditionalOperation ternary => (ternary.Condition, ternary.WhenTrue, ternary.WhenFalse),
        _ when labelMethod?.Body?.Statements is [IfStatementSyntax { Else: null } guard, ReturnStatementSyntax tail] =>
            (Operation("Policy.cs", guard.Condition), Operation("Policy.cs", ReturnExpression(guard.Statement)),
                Operation("Policy.cs", tail.Expression)),
        _ => (null, null, null),
    };
    var (condition, missing, present) = branches;
    if (NullCondition(condition) && missing is not null && present is not null)
    {
        var escaped = present as IInvocationOperation;
        Require(StringValue(missing, "X_MR41") && ApiShape(escaped, "Escape") &&
                escaped!.Arguments.Length == 1 && OriginalParameter(Argument(escaped, 0)),
            "E043", "Policy.cs", "nullable display rule not reflected; preserve null and non-null paths");
    }
    else if (label is IInvocationOperation direct && ApiShape(direct, "Escape") && OriginalParameter(Argument(direct, 0)))
        Require(false, "E043", "Policy.cs", "nullable display rule not reflected; Escape is called without a null guard");
    else if (label is ICoalesceOperation unguarded && OriginalParameter(unguarded.Value))
        Require(false, "E043", "Policy.cs", "nullable display rule not reflected; non-null path is not escaped");
    else
        Require(false, "Q901", "Policy.cs", "unsupported nullable display expression", status: 2);
}
else if (label is ICoalesceOperation liveValue)
    Require(OriginalParameter(liveValue.Value) && StringValue(liveValue.WhenNull, "original"),
        "E043", "Policy.cs", "unchanged live display rule was modified");
else if (label is IConditionalOperation conditional && NullCondition(conditional.Condition) &&
         conditional.WhenFalse is IInvocationOperation escaped && ApiShape(escaped, "Escape"))
    Require(false, "E043", "Policy.cs", "live display rule must not escape the non-null value");
else
    Require(false, "Q901", "Policy.cs", "unsupported live display expression", status: 2);

var policy = trees["Policy.cs"];
var field = policy.GetRoot().DescendantNodes().OfType<VariableDeclaratorSyntax>()
    .SingleOrDefault(node => node.Identifier.ValueText == "Mode");
Require(field is not null && compilation.GetSemanticModel(policy).GetDeclaredSymbol(field) is IFieldSymbol mode &&
        mode.IsConst && mode.ConstantValue as string == args[0], "E044", "Policy.cs", "read-only policy guard changed");
return result;
